# epf-build v1.37 — Build external data processor or report (EPF/ERF) from XML sources
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
# NB: *nix-раскладку платформы (/opt/1cv8/<ver>/1cv8, без .exe) знает только .py-порт — PS на *nix не исполняется.
<#
.SYNOPSIS
    Сборка внешней обработки/отчёта 1С из XML-исходников

.DESCRIPTION
    Собирает EPF/ERF-файл из XML-исходников с помощью платформы 1С.
    Общий скрипт для epf-build и erf-build.

.PARAMETER V8Path
    Путь к каталогу bin платформы или к 1cv8.exe

.PARAMETER InfoBasePath
    Путь к файловой информационной базе

.PARAMETER InfoBaseServer
    Сервер 1С (для серверной базы)

.PARAMETER InfoBaseRef
    Имя базы на сервере

.PARAMETER UserName
    Имя пользователя 1С

.PARAMETER Password
    Пароль пользователя

.PARAMETER SourceFile
    Путь к корневому XML-файлу исходников

.PARAMETER OutputFile
    Путь к выходному EPF/ERF-файлу

.PARAMETER ConfigSrc
    Каталог XML-выгрузки целевой конфигурации (общие модули для проверки исходников)

.PARAMETER AdditionalV8Arguments
    Дополнительные аргументы запуска 1cv8.exe (например /UseHwLicenses+)

.PARAMETER AdditionalIbcmdArguments
    Дополнительные аргументы запуска ibcmd (форма --ключ=значение)

.EXAMPLE
    .\epf-build.ps1 -InfoBasePath "C:\Bases\MyDB" -SourceFile "src\МояОбработка.xml" -OutputFile "build\МояОбработка.epf"

.EXAMPLE
    .\epf-build.ps1 -InfoBasePath "C:\Bases\MyDB" -SourceFile "src\МойОтчёт.xml" -OutputFile "build\МойОтчёт.erf"
#>

[CmdletBinding(PositionalBinding=$false)]
param(
    [Parameter(Mandatory=$false)]
    [string]$V8Path,

    [Parameter(Mandatory=$false)]
    [string]$InfoBasePath,

    [Parameter(Mandatory=$false)]
    [string]$InfoBaseServer,

    [Parameter(Mandatory=$false)]
    [string]$InfoBaseRef,

    [Parameter(Mandatory=$false)]
    [string]$UserName,

    [Parameter(Mandatory=$false)]
    [string]$Password,

    [Parameter(Mandatory=$true)]
    [string]$SourceFile,

    [Parameter(Mandatory=$true)]
    [string]$OutputFile,

    # Что проверить в исходниках перед сборкой: modules (синтаксис в контекстах), handlers,
    # unreferenced, empty-handlers, config; off — не проверять. По умолчанию modules,handlers.
    [Parameter(Mandatory=$false)]
    [string]$Checks,

    # Контексты синтаксической проверки. По умолчанию ThinClient,Server.
    [Parameter(Mandatory=$false)]
    [string]$Context,
    # Выгрузка конфигурации, в которой будет работать обработка: её общие модули видны проверке.
    # Без параметра берётся configSrc базы из .v8-project.json.
    [Parameter(Mandatory=$false)]
    [string]$ConfigSrc,

    [Parameter(Mandatory=$false)]
    [string[]]$AdditionalV8Arguments = @(),

    [Parameter(Mandatory=$false)]
    [string[]]$AdditionalIbcmdArguments = @()
)

# Необработанная ошибка (напр. привязка параметра) внутри try/finally без catch завершала
# скрипт с кодом 0 — ложный успех без запуска платформы. Любая такая ошибка — код 1.
# py-порт: необработанное исключение и так даёт код 1.
trap { Write-Host "Error: $($_.Exception.Message) ($($_.InvocationInfo.ScriptName):$($_.InvocationInfo.ScriptLineNumber))" -ForegroundColor Red; exit 1 }

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8


# --- Additional platform arguments ---
$script:V8OwnedKeys = @(
    'DESIGNER', 'ENTERPRISE', 'CREATEINFOBASE', 'CONFIG',
    '/F', '/S', '/N', '/P', '/Out', '/DisableStartupDialogs',
    '/UseTemplate', '/AddToList', '/Execute', '/C', '/URL', '/UC',
    '/DumpIB', '/RestoreIB', '/DumpCfg', '/LoadCfg',
    '/DumpConfigToFiles', '/LoadConfigFromFiles', '/UpdateDBCfg',
    '/DumpExternalDataProcessorOrReportToFiles', '/LoadExternalDataProcessorOrReportFromFiles'
)
# Пакетные команды платформы. В одной командной строке DESIGNER выполняет ТОЛЬКО ПОСЛЕДНЮЮ,
# остальные молча отбрасывает (проверено на 8.3.24: /LoadConfigFromFiles вместе с
# /CheckCanApplyConfigurationExtensions завершились кодом 0 с пустым логом, и загрузка НЕ
# состоялась). Такая команда в дополнительных аргументах подменяет собой операцию навыка, а навык
# отчитывается успехом. Дополнительные аргументы — это опции, а не режимы.
$script:V8BatchKeys = @(
    '/CheckConfig', '/CheckModules', '/CheckCanApplyConfigurationExtensions',
    '/DumpDBCfgList', '/DeleteCfg', '/UpdateCfg', '/CompareCfg', '/MergeCfg',
    '/ManageCfgSupport', '/RollbackCfg', '/ConvertFiles'
)

$script:IbcmdOwnedKeys = @(
    '--db-path', '--data', '--out', '--file', '--load', '--restore',
    '--import', '--export', '--apply', '--force', '--create-database',
    '--user', '--password'
)
$script:V8SecretKeys = @('/P', '/UC', '/WSP', '/AWSP', '/N')
$script:IbcmdSecretKeys = @('--password', '--token', '--db-pwd', '--user')

# --- secret:// password references -----------------------------------------
# A password may be a reference resolved by the skill itself; only `env` and providers from the
# user's trusted config are resolved. Every other string is a literal password. The value never
# reaches stdout/stderr or an error message.
$script:SecretPrefix = 'secret://'
$script:SecretConfigEnv = 'CC_1C_SKILLS_SECRETS_CONFIG'
$script:SecretConfigVersion = 1
$script:SecretDefaultTimeoutMs = 10000
$script:SecretMaxStdoutBytes = 1048576
$script:SecretMaxTimeoutMs = 300000
$script:SecretProviderRegex = '^[A-Za-z0-9][A-Za-z0-9._-]*$'

function Test-SecretReference {
    param([AllowNull()][object]$Value)
    return ($Value -is [string]) -and $Value.StartsWith($script:SecretPrefix, [StringComparison]::Ordinal)
}

function Get-SecretDisplayRef {
    param([string]$Ref)
    $s = ($Ref -replace '\s+', ' ').Trim()
    if ($s.Length -gt 200) { return $s.Substring(0, 197) + '...' }
    return $s
}

function ConvertFrom-SecretReference {
    param([string]$Value)
    if (-not (Test-SecretReference $Value)) { return $null }
    $rest = $Value.Substring($script:SecretPrefix.Length)
    $i = $rest.IndexOf('/')
    if ($i -le 0) { return $null }
    $provider = $rest.Substring(0, $i)
    $ref = $rest.Substring($i + 1)
    if ($ref -eq '' -or $provider -notmatch $script:SecretProviderRegex) { return $null }
    return @{ Provider = $provider; Ref = $ref }
}

function Get-SecretEnvValue {
    param([string]$Name)
    try {
        $v = [Environment]::GetEnvironmentVariable($Name)
        if ($null -eq $v) { return @{ Exists = $false; Value = $null } }
        return @{ Exists = $true; Value = $v }
    } catch {
        return @{ Exists = $false; Value = $null }
    }
}

function Test-SecretAbsolutePath {
    param([string]$Path)
    if ([string]::IsNullOrEmpty($Path)) { return $false }
    if ($Path -match '^[A-Za-z]:[\\/]') { return $true }
    if ($Path.StartsWith('\\') -or $Path.StartsWith('/')) { return $true }
    return $false
}

function Get-SecretConfigPath {
    $override = Get-SecretEnvValue $script:SecretConfigEnv
    if ($override.Exists) {
        if (-not (Test-SecretAbsolutePath $override.Value)) {
            throw "$($script:SecretConfigEnv) must be an absolute path"
        }
        return @{ Path = $override.Value; Explicit = $true }
    }
    $onWindows = ([System.Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT)
    if ($onWindows) {
        $base = [Environment]::GetFolderPath('ApplicationData')
        if (-not $base) {
            $homeDir = [Environment]::GetFolderPath('UserProfile')
            if (-not $homeDir) { throw "cannot determine the user config directory; set $($script:SecretConfigEnv)" }
            $base = Join-Path $homeDir 'AppData\Roaming'
        }
    } else {
        $base = $env:XDG_CONFIG_HOME
        if (-not $base -or -not (Test-SecretAbsolutePath $base)) {
            $homeDir = $env:HOME
            if (-not $homeDir) { throw "cannot determine the user config directory; set $($script:SecretConfigEnv)" }
            $base = Join-Path $homeDir '.config'
        }
    }
    return @{ Path = (Join-Path (Join-Path $base 'cc-1c-skills') 'secrets.json'); Explicit = $false }
}

function Join-Win32CommandLine {
    # Port of CPython's subprocess.list2cmdline: the only correct way to turn an argv array into
    # a Windows command line (ProcessStartInfo.ArgumentList does not exist on .NET Framework).
    param([string[]]$Parts)
    $sb = New-Object System.Text.StringBuilder
    foreach ($arg in $Parts) {
        if ($sb.Length -gt 0) { [void]$sb.Append(' ') }
        $a = if ($null -eq $arg) { '' } else { [string]$arg }
        $needQuote = ($a -eq '') -or ($a -match '[ \t]')
        if ($needQuote) { [void]$sb.Append('"') }
        $bs = 0
        foreach ($ch in $a.ToCharArray()) {
            if ($ch -eq '\') { $bs++; continue }
            if ($ch -eq '"') {
                if ($bs -gt 0) { [void]$sb.Append(('\' * ($bs * 2 + 1))) } else { [void]$sb.Append('\') }
                [void]$sb.Append('"')
                $bs = 0
                continue
            }
            if ($bs -gt 0) { [void]$sb.Append(('\' * $bs)); $bs = 0 }
            [void]$sb.Append($ch)
        }
        if ($bs -gt 0) {
            if ($needQuote) { [void]$sb.Append(('\' * ($bs * 2))) } else { [void]$sb.Append(('\' * $bs)) }
        }
        if ($needQuote) { [void]$sb.Append('"') }
    }
    return $sb.ToString()
}

function Initialize-SecretProcess {
    # Process.Start would hand the provider every inheritable handle we hold (the caller's
    # stdout among them); a lingering grandchild could keep it open after we exit. This type
    # passes only the three stdio handles, like the platform launcher above. Compiled once.
    if ($null -ne $script:secretProcessReady) { return $script:secretProcessReady }
    $script:secretProcessReady = $false
    try {
        Add-Type -ErrorAction Stop -TypeDefinition @'
    using System;
    using System.ComponentModel;
    using System.Diagnostics;
    using System.IO;
    using System.Runtime.InteropServices;
    using System.Text;
    using System.Threading;
    using Microsoft.Win32.SafeHandles;

    public static class SecretProviderProcess {
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        struct STARTUPINFO {
            public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
            public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
            public short wShowWindow, cbReserved2;
            public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
        }
        [StructLayout(LayoutKind.Sequential)]
        struct STARTUPINFOEX { public STARTUPINFO StartupInfo; public IntPtr lpAttributeList; }
        [StructLayout(LayoutKind.Sequential)]
        struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }
        [StructLayout(LayoutKind.Sequential)]
        struct SECURITY_ATTRIBUTES { public int nLength; public IntPtr lpSecurityDescriptor; public bool bInheritHandle; }

        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool CreatePipe(out IntPtr read, out IntPtr write, ref SECURITY_ATTRIBUTES sa, int size);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool SetHandleInformation(IntPtr h, int mask, int flags);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool UpdateProcThreadAttribute(IntPtr list, int flags, IntPtr attr, IntPtr value, IntPtr size, IntPtr prev, IntPtr retSize);
        [DllImport("kernel32.dll")]
        static extern void DeleteProcThreadAttributeList(IntPtr list);
        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern bool CreateProcess(string app, StringBuilder cmd, IntPtr pa, IntPtr ta, bool inherit, int flags, IntPtr env, string cwd, ref STARTUPINFOEX si, out PROCESS_INFORMATION pi);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern int WaitForSingleObject(IntPtr h, int ms);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetExitCodeProcess(IntPtr h, out int code);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool CloseHandle(IntPtr h);
        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern IntPtr CreateFile(string name, uint access, uint share, ref SECURITY_ATTRIBUTES sa, uint creation, uint flags, IntPtr template);

        const int HANDLE_FLAG_INHERIT = 1;
        const int STARTF_USESTDHANDLES = 0x100;
        const int EXTENDED_STARTUPINFO_PRESENT = 0x80000;
        const int CREATE_NO_WINDOW = 0x8000000;
        const int WAIT_TIMEOUT = 0x102;
        const uint GENERIC_WRITE = 0x40000000;
        const uint FILE_SHARE_READ = 1;
        const uint FILE_SHARE_WRITE = 2;
        const uint OPEN_EXISTING = 3;
        static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x20002;
        static readonly IntPtr INVALID_HANDLE = new IntPtr(-1);

        class Sink { public MemoryStream Buf = new MemoryStream(); public volatile bool Overflow; }

        public static int Run(string exe, string arguments, int timeoutMs, int maxStdout,
                              out byte[] stdout, out int exitCode, out string error) {
            stdout = new byte[0]; exitCode = -1; error = null;
            var sa = new SECURITY_ATTRIBUTES();
            sa.nLength = Marshal.SizeOf(sa);
            sa.bInheritHandle = true;
            IntPtr inR = IntPtr.Zero, inW = IntPtr.Zero, outR = IntPtr.Zero, outW = IntPtr.Zero;
            IntPtr errNul = IntPtr.Zero, attrs = IntPtr.Zero, handles = IntPtr.Zero;
            bool attrsReady = false, started = false;
            var pi = new PROCESS_INFORMATION();
            try {
                if (!CreatePipe(out inR, out inW, ref sa, 0) || !CreatePipe(out outR, out outW, ref sa, 0))
                    throw new Win32Exception();
                errNul = CreateFile("NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, ref sa, OPEN_EXISTING, 0, IntPtr.Zero);
                if (errNul == INVALID_HANDLE) throw new Win32Exception();
                SetHandleInformation(inW, HANDLE_FLAG_INHERIT, 0);
                SetHandleInformation(outR, HANDLE_FLAG_INHERIT, 0);

                var size = IntPtr.Zero;
                InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
                attrs = Marshal.AllocHGlobal(size);
                if (!InitializeProcThreadAttributeList(attrs, 1, 0, ref size)) throw new Win32Exception();
                attrsReady = true;
                handles = Marshal.AllocHGlobal(3 * IntPtr.Size);
                Marshal.WriteIntPtr(handles, 0, inR);
                Marshal.WriteIntPtr(handles, IntPtr.Size, outW);
                Marshal.WriteIntPtr(handles, 2 * IntPtr.Size, errNul);
                if (!UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                    (IntPtr)(3 * IntPtr.Size), IntPtr.Zero, IntPtr.Zero)) throw new Win32Exception();

                var si = new STARTUPINFOEX();
                si.StartupInfo.cb = Marshal.SizeOf(si);
                si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
                si.StartupInfo.hStdInput = inR;
                si.StartupInfo.hStdOutput = outW;
                si.StartupInfo.hStdError = errNul;
                si.lpAttributeList = attrs;
                var program = exe.Length > 1 && exe[0] == '"' && exe[exe.Length - 1] == '"'
                    ? exe : "\"" + exe + "\"";
                var cmd = new StringBuilder(program + (string.IsNullOrEmpty(arguments) ? "" : " " + arguments));
                if (!CreateProcess(null, cmd, IntPtr.Zero, IntPtr.Zero, true,
                    EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW, IntPtr.Zero, null, ref si, out pi)) {
                    var e = new Win32Exception();
                    throw new Win32Exception(e.NativeErrorCode, e.Message.Replace("%1", exe));
                }
                started = true;
            } catch (Exception ex) {
                error = ex.Message;
                return 1;
            } finally {
                foreach (var h in new[] { inR, outW, errNul, inW }) {
                    if (h != IntPtr.Zero && h != INVALID_HANDLE) CloseHandle(h);
                }
                if (!started) {
                    if (outR != IntPtr.Zero) CloseHandle(outR);
                }
                if (attrsReady) DeleteProcThreadAttributeList(attrs);
                if (attrs != IntPtr.Zero) Marshal.FreeHGlobal(attrs);
                if (handles != IntPtr.Zero) Marshal.FreeHGlobal(handles);
            }
            CloseHandle(pi.hThread);

            var sink = new Sink();
            var reader = Drain(outR, sink, maxStdout);
            int status = 0;
            int waited = 0;
            try {
                while (true) {
                    int r = WaitForSingleObject(pi.hProcess, 100);
                    if (r == 0) break;
                    if (r != WAIT_TIMEOUT) { status = 1; error = "wait failed"; break; }
                    waited += 100;
                    if (sink.Overflow) {
                        KillTree(pi.dwProcessId);
                        WaitForSingleObject(pi.hProcess, 2000);
                        status = 3;
                        break;
                    }
                    if (waited >= timeoutMs) {
                        KillTree(pi.dwProcessId);
                        WaitForSingleObject(pi.hProcess, 2000);
                        status = 2;
                        break;
                    }
                }
                if (status == 0 && !GetExitCodeProcess(pi.hProcess, out exitCode)) {
                    status = 1;
                    error = "GetExitCodeProcess failed";
                }
            } finally {
                CloseHandle(pi.hProcess);
            }
            reader.Join(1000);
            if (status == 0 && sink.Overflow) status = 3;
            if (status == 0) {
                lock (sink.Buf) stdout = sink.Buf.ToArray();
            }
            return status;
        }

        static Thread Drain(IntPtr handle, Sink sink, int max) {
            var t = new Thread(() => {
                try {
                    using (var fs = new FileStream(new SafeFileHandle(handle, true), FileAccess.Read, 4096, false)) {
                        var chunk = new byte[65536];
                        int n;
                        while ((n = fs.Read(chunk, 0, chunk.Length)) > 0) {
                            lock (sink.Buf) {
                                sink.Buf.Write(chunk, 0, n);
                                if (sink.Buf.Length > max) { sink.Overflow = true; break; }
                            }
                        }
                    }
                } catch (Exception) { }
            });
            t.IsBackground = true;
            t.Start();
            return t;
        }

        static void KillTree(int pid) {
            try {
                var psi = new ProcessStartInfo("taskkill", "/PID " + pid + " /T /F");
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                using (var p = Process.Start(psi)) {
                    if (p != null) p.WaitForExit(5000);
                }
            } catch (Exception) { }
        }
    }
'@
        $script:secretProcessReady = $true
    } catch { }
    return $script:secretProcessReady
}

function Read-SecretProviderEntry {
    param([string]$ConfigPath, [string]$Name, [object]$Entry)
    if ($Name -notmatch $script:SecretProviderRegex) {
        throw "${ConfigPath}: invalid provider name `"$Name`""
    }
    if ($Name -ceq 'env') {
        throw "${ConfigPath}: provider name `"env`" is reserved"
    }
    if ($Entry -isnot [PSCustomObject]) {
        throw "${ConfigPath}: provider `"$Name`" must be an object"
    }
    foreach ($p in $Entry.PSObject.Properties) {
        if (-not (@('command', 'args', 'timeoutMs') -ccontains $p.Name)) {
            throw "${ConfigPath}: provider `"$Name`": unknown key `"$($p.Name)`""
        }
    }
    $commandProp = $Entry.PSObject.Properties['command']
    $commandValue = if ($commandProp) { $commandProp.Value } else { $null }
    if (($commandValue -isnot [string]) -or [string]::IsNullOrWhiteSpace([string]$commandValue)) {
        throw "${ConfigPath}: provider `"$Name`": `"command`" must be a non-empty string"
    }
    $command = ([string]$commandValue).Trim()
    $argsProp = $Entry.PSObject.Properties['args']
    if ($null -eq $argsProp -or $argsProp.Value -isnot [System.Array]) {
        throw "${ConfigPath}: provider `"$Name`": `"args`" must be an array of strings"
    }
    $argList = @($argsProp.Value)
    foreach ($a in $argList) {
        if ($a -isnot [string]) {
            throw "${ConfigPath}: provider `"$Name`": `"args`" must be an array of strings"
        }
    }
    $hasRef = $false
    foreach ($a in $argList) { if ($a.Contains('{ref}')) { $hasRef = $true } }
    if (-not $hasRef) {
        throw "${ConfigPath}: provider `"$Name`": `"args`" must contain `"{ref}`""
    }
    $timeoutMs = $null
    $timeoutProp = $Entry.PSObject.Properties['timeoutMs']
    if ($timeoutProp) {
        $t = $timeoutProp.Value
        $badType = ($t -is [bool]) -or (($t -isnot [int]) -and ($t -isnot [long]))
        if ($badType -or $t -le 0 -or $t -gt $script:SecretMaxTimeoutMs) {
            throw "${ConfigPath}: provider `"$Name`": `"timeoutMs`" must be a positive integer <= $($script:SecretMaxTimeoutMs)"
        }
        $timeoutMs = [int]$t
    }
    return @{ Command = $command; Args = $argList; TimeoutMs = $timeoutMs }
}

function Read-SecretConfig {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return @{
            Path = $Path
            Exists = $false
            Providers = (New-Object 'System.Collections.Generic.Dictionary[string,object]' -ArgumentList ([System.StringComparer]::Ordinal))
        }
    }
    try {
        $raw = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    } catch {
        throw "${Path}: cannot read the config ($($_.Exception.Message))"
    }
    try {
        $value = $raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "${Path}: not valid JSON"
    }
    if ($null -eq $value -or $value -isnot [PSCustomObject]) {
        throw "${Path}: the top level must be an object"
    }
    $versionProp = $value.PSObject.Properties['version']
    if ($null -eq $versionProp) {
        throw "${Path}: `"version`": $($script:SecretConfigVersion) is required (this is not a cc-1c-skills secrets config)"
    }
    $version = $versionProp.Value
    $badVersionType = ($version -is [bool]) -or (($version -isnot [int]) -and ($version -isnot [long]))
    if ($badVersionType -or $version -ne $script:SecretConfigVersion) {
        throw "${Path}: unsupported `"version`": $($version | ConvertTo-Json -Compress) (expected $($script:SecretConfigVersion))"
    }
    $providers = New-Object 'System.Collections.Generic.Dictionary[string,object]' -ArgumentList ([System.StringComparer]::Ordinal)
    foreach ($p in $value.PSObject.Properties) {
        if ($p.Name -ceq 'version') { continue }
        $providers[$p.Name] = (Read-SecretProviderEntry -ConfigPath $Path -Name $p.Name -Entry $p.Value)
    }
    return @{ Path = $Path; Exists = $true; Providers = $providers }
}

function Invoke-SecretProviderProcess {
    param([string]$Command, [string[]]$ProcArgs, [int]$TimeoutMs)
    $arguments = Join-Win32CommandLine $ProcArgs
    if (Initialize-SecretProcess) {
        $outBytes = $null
        $exitCode = -1
        $err = $null
        $status = [SecretProviderProcess]::Run($Command, $arguments, $TimeoutMs, $script:SecretMaxStdoutBytes,
            [ref]$outBytes, [ref]$exitCode, [ref]$err)
        return @{ Status = $status; Stdout = $outBytes; ExitCode = $exitCode; Error = $err }
    }
    # No compiler: Process.Start leaks our handles, but the timeout still bounds the wait.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Command
    $psi.Arguments = $arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
    try {
        $p = [Diagnostics.Process]::Start($psi)
    } catch {
        return @{ Status = 1; Stdout = $null; ExitCode = -1; Error = $_.Exception.Message }
    }
    $p.StandardInput.Close()
    $outMs = New-Object IO.MemoryStream
    $errTask = $p.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
    $outTask = $p.StandardOutput.BaseStream.CopyToAsync($outMs)
    if (-not $p.WaitForExit($TimeoutMs)) {
        & taskkill.exe /PID $p.Id /T /F 2>$null | Out-Null
        [void]$p.WaitForExit(5000)
        return @{ Status = 2; Stdout = $null; ExitCode = -1; Error = $null }
    }
    $tasks = [Threading.Tasks.Task[]]@($outTask, $errTask)
    if (-not [Threading.Tasks.Task]::WaitAll($tasks, 1000)) {
        # A grandchild may hold the pipe; partial stdout must not become the password.
        & taskkill.exe /PID $p.Id /T /F 2>$null | Out-Null
        [void]$p.WaitForExit(5000)
        return @{ Status = 2; Stdout = $null; ExitCode = -1; Error = $null }
    }
    if ($outMs.Length -gt $script:SecretMaxStdoutBytes) {
        return @{ Status = 3; Stdout = $null; ExitCode = -1; Error = $null }
    }
    return @{ Status = 0; Stdout = $outMs.ToArray(); ExitCode = $p.ExitCode; Error = $null }
}

function Invoke-SecretProvider {
    param([string]$Provider, [object]$Spec, [string]$Ref)
    $timeout = if ($Spec.TimeoutMs) { [int]$Spec.TimeoutMs } else { $script:SecretDefaultTimeoutMs }
    $arguments = @($Spec.Args | ForEach-Object { $_.Replace('{ref}', $Ref) })
    $result = Invoke-SecretProviderProcess -Command $Spec.Command -ProcArgs $arguments -TimeoutMs $timeout
    $label = "secret://$Provider/$(Get-SecretDisplayRef $Ref)"
    switch ($result.Status) {
        0 { }
        1 {
            $hint = if ($Spec.Command -match '\.(cmd|bat)$') {
                ' (a Windows .cmd/.bat shim needs an .exe or a Node adapter; shell is disabled)'
            } else { '' }
            throw "${label}: cannot start provider `"$Provider`": $($result.Error)$hint"
        }
        2 { throw "${label}: provider `"$Provider`" timed out after $timeout ms" }
        3 { throw "${label}: provider `"$Provider`" output exceeded $($script:SecretMaxStdoutBytes) bytes" }
        default { throw "${label}: provider `"$Provider`" failed" }
    }
    if ($result.ExitCode -ne 0) {
        throw "${label}: provider `"$Provider`" failed (exit $($result.ExitCode))"
    }
    $value = [Text.Encoding]::UTF8.GetString($result.Stdout)
    if ($value.EndsWith("`r`n")) { $value = $value.Substring(0, $value.Length - 2) }
    elseif ($value.EndsWith("`n")) { $value = $value.Substring(0, $value.Length - 1) }
    if ($value -eq '') { throw "${label}: provider `"$Provider`" returned an empty value" }
    return $value
}

function Resolve-SecretValue {
    param([AllowNull()][AllowEmptyString()][string]$Value)
    if (-not (Test-SecretReference $Value)) { return $Value }
    $parsed = ConvertFrom-SecretReference $Value
    if ($null -eq $parsed) { return $Value }
    $provider = $parsed.Provider
    $ref = $parsed.Ref
    if ($provider -ceq 'env') {
        $envValue = Get-SecretEnvValue $ref
        if (-not $envValue.Exists) {
            $shown = Get-SecretDisplayRef $ref
            throw "secret://env/${shown}: environment variable ${shown} is not set"
        }
        return $envValue.Value
    }
    $cfg = Get-SecretConfigPath
    $config = Read-SecretConfig -Path $cfg.Path
    if ($cfg.Explicit -and -not $config.Exists) {
        throw "$($cfg.Path): secrets config not found ($($script:SecretConfigEnv))"
    }
    if (-not $config.Providers.ContainsKey($provider)) { return $Value }
    $spec = $config.Providers[$provider]
    return Invoke-SecretProvider -Provider $provider -Spec $spec -Ref $ref
}

function Assert-NoSecretReference {
    param([string]$Name, [AllowNull()][string]$Value)
    if (Test-SecretReference $Value) {
        throw "${Name}: secret:// references are supported for the password only"
    }
}
function Test-ArgKeyMatch {
    # A token matches a key when it equals the key, or starts with it and the next
    # character is not a letter — catches glued /N"user" and --password=x, while
    # keeping /ClearCache distinct from /C.
    param([string]$Token, [string]$Key)
    if ($Token.Length -lt $Key.Length) { return $false }
    if (-not $Token.Substring(0, $Key.Length).Equals($Key, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    if ($Token.Length -eq $Key.Length) { return $true }
    return -not [char]::IsLetter($Token[$Key.Length])
}

function Get-ProjectExtraArgs {
    # v8args / ibcmdargs from .v8-project.json — same upward walk as v8path.
    param([string]$Name)
    $dir = (Get-Location).ProviderPath
    while ($dir) {
        $pf = Join-Path $dir ".v8-project.json"
        if (Test-Path $pf) {
            try {
                $j = Get-Content $pf -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($j.$Name) { return @($j.$Name | ForEach-Object { [string]$_ }) }
            } catch {}
            return @()
        }
        $parent = Split-Path $dir -Parent
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    return @()
}

function ConvertTo-QuotedIfNeeded {
    # Extra arguments come from the caller unquoted; the 1cv8 command line is joined
    # verbatim, so a token with a space needs quotes of its own. Без кавычек платформа молча
    # режет значение по пробелу (замер 2026-11-10: «/Out C:\a b\x.txt» пишет лог в «C:\a»).
    param([string]$Token)
    if ($Token -and ($Token.Contains(' ') -or $Token.Contains("`t")) -and -not $Token.Contains('"')) {
        return '"' + $Token + '"'
    }
    return $Token
}

function ConvertTo-QuotedText {
    # Free text (user, password, comment, label, list name) framed in quotes for the 1cv8
    # command line. 1C reads a doubled quote inside the value as one; a lone quote ends the
    # value, and the rest is dropped silently (замер 2026-11-14: «-comment» хранилища
    # сохраняется до кавычки, exit 0). «\"» 1C не понимает.
    param([string]$Value)
    return '"' + $Value.Replace('"', '""') + '"'
}

function Assert-ExtraArgs {
    # The platform accepts only one batch operation, and a duplicate connection or
    # output key fails with an opaque 1C error — reject what the skill owns itself.
    param([string[]]$ExtraArgs, [string]$Engine, [hashtable]$Hints)
    $paramName = if ($Engine -eq 'ibcmd') { '-AdditionalIbcmdArguments' } else { '-AdditionalV8Arguments' }
    $owned = if ($Engine -eq 'ibcmd') { $script:IbcmdOwnedKeys } else { $script:V8OwnedKeys }
    foreach ($tok in $ExtraArgs) {
        if ($Engine -eq 'ibcmd' -and $tok -notmatch '^-') {
            Write-Host "Error: '$tok' is a positional token — pass values as --key=value ($paramName cannot extend the ibcmd command)" -ForegroundColor Red
            exit 1
        }
        if ($Engine -ne 'ibcmd') {
            foreach ($b in $script:V8BatchKeys) {
                if (Test-ArgKeyMatch $tok $b) {
                    Write-Host "Error: $b is a batch command; passed via $paramName it would replace the skill's own operation (a command line runs only its last batch command)" -ForegroundColor Red
                    exit 1
                }
            }
        }
        foreach ($k in $owned) {
            if (Test-ArgKeyMatch $tok $k) {
                $hint = ''
                if ($Hints -and $Hints.ContainsKey($k)) { $hint = " (use $($Hints[$k]))" }
                Write-Host "Error: $k is controlled by the skill and cannot be passed via $paramName$hint" -ForegroundColor Red
                exit 1
            }
        }
    }
}

function Resolve-ExtraArgs {
    # Pick the argument list for the selected engine and validate it. An explicitly passed
    # parameter for the other engine is an error; the same keys coming from .v8-project.json
    # simply do not apply — a project may describe both engines.
    param([string]$Engine, [string[]]$V8Extra, [string[]]$IbcmdExtra, [hashtable]$Hints)
    # powershell.exe -File — how skills are invoked — cannot bind an array parameter:
    # space-separated values spill into positional ones, a comma-joined list arrives as a
    # single token. So accept the repo's list convention (comma-separated) and split here;
    # a native array call keeps working. A value containing a comma is not supported.
    $V8Extra = @($V8Extra | ForEach-Object { $_ -split ',' } | Where-Object { $_ -ne '' })
    $IbcmdExtra = @($IbcmdExtra | ForEach-Object { $_ -split ',' } | Where-Object { $_ -ne '' })
    if ($Engine -eq 'ibcmd' -and $V8Extra.Count -gt 0) {
        Write-Host "Error: -AdditionalV8Arguments applies to 1cv8 only; the selected engine is ibcmd (use -AdditionalIbcmdArguments)" -ForegroundColor Red
        exit 1
    }
    if ($Engine -ne 'ibcmd' -and $IbcmdExtra.Count -gt 0) {
        Write-Host "Error: -AdditionalIbcmdArguments applies to ibcmd only; the selected engine is 1cv8 (use -AdditionalV8Arguments)" -ForegroundColor Red
        exit 1
    }
    if ($Engine -eq 'ibcmd') {
        $extra = @(Get-ProjectExtraArgs 'ibcmdargs') + @($IbcmdExtra)
    } else {
        $extra = @(Get-ProjectExtraArgs 'v8args') + @($V8Extra)
    }
    if ($extra.Count -gt 0) { Assert-ExtraArgs $extra $Engine $Hints }
    # Plain return, no comma trick: the caller re-collects with @(...), and ,@() there
    # would nest the array — the tokens would then be glued into one argument.
    return $extra
}

function Format-ArgsForDisplay {
    # Redact values of secret-prone keys in glued, =-joined and separate forms.
    # Matching here is a plain prefix (no letter rule): over-masking costs nothing,
    # a leaked password does.
    param([string[]]$ArgList, [string]$Engine)
    $keys = if ($Engine -eq 'ibcmd') { $script:IbcmdSecretKeys } else { $script:V8SecretKeys }
    $res = @()
    $maskNext = $false
    foreach ($tok in $ArgList) {
        if ($maskNext) { $res += '***'; $maskNext = $false; continue }
        $hit = $null
        foreach ($k in $keys) {
            if ($tok.Length -ge $k.Length -and $tok.Substring(0, $k.Length).Equals($k, [System.StringComparison]::OrdinalIgnoreCase)) { $hit = $k; break }
        }
        if (-not $hit) { $res += $tok; continue }
        if ($tok.Length -eq $hit.Length) { $res += $tok; $maskNext = $true }
        elseif ($tok[$hit.Length] -eq '=') { $res += ($hit + '=***') }
        else { $res += ($hit + '***') }
    }
    return ,$res
}

function ConvertTo-CleanPath {
    # Forgive what is unambiguous in a path the caller passed: surrounding whitespace,
    # surrounding quotes that survived shell parsing, a trailing separator. A quote left
    # inside afterwards cannot be part of a real path — reject it by name instead of letting
    # 1C answer with its opaque "Неверные или отсутствующие параметры соединения".
    param([string]$Value, [string]$ParamName)
    if (-not $Value) { return $Value }
    $v = $Value.Trim()
    if ($v.Length -ge 2 -and $v[0] -eq $v[-1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
        $v = $v.Substring(1, $v.Length - 2).Trim()
    }
    # «C:x» — от текущего каталога диска C, своего у каждого процесса: смысл не угадать, почти
    # всегда это опечатка в «C:\x». Отказ с подсказкой, а не путь «где-то» у платформы.
    if ($v -match '^[A-Za-z]:(?![\\/])') {
        $drive = $v.Substring(0, 2)
        Write-Host "Error: $ParamName is relative to the current directory of drive $drive ($Value) - use $drive\$($v.Substring(2)) or a path without a drive" -ForegroundColor Red
        exit 1
    }
    if ($v.Length -gt 3 -and ($v[-1] -eq '\' -or $v[-1] -eq '/')) { $v = $v.Substring(0, $v.Length - 1) }
    if ($v.Contains('"')) {
        Write-Host "Error: $ParamName contains a quote character: $Value" -ForegroundColor Red
        exit 1
    }
    return $v
}

$V8Path = ConvertTo-CleanPath $V8Path '-V8Path'
$InfoBasePath = ConvertTo-CleanPath $InfoBasePath '-InfoBasePath'
function Resolve-InfoBasePath {
    # Относительный путь к базе — от корня проекта (каталог .v8-project.json, вверх от рабочего
    # каталога), как configSrc; без файла проекта — от рабочего каталога. Платформе уходит только
    # абсолютный: ibcmd считает относительный --db-path от каталога --data, а он у навыков временный.
    # Абсолютный — только с диском и разделителем или UNC: «\x» .NET считает корневым, а платформа
    # разрешила бы его от своего каталога; «\x» берёт диск базового каталога. «C:x» отклоняет ещё
    # ConvertTo-CleanPath. Хвостовые разделители срезаются, но корень («C:\») остаётся корнем.
    param([string]$Path)
    if (-not $Path) { return $Path }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|[\\/]{2})') {
        $cwd = (Get-Location).ProviderPath
        $base = $cwd
        $d = $cwd
        for ($i = 0; $i -lt 20 -and $d; $i++) {
            if (Test-Path -LiteralPath (Join-Path $d ".v8-project.json")) { $base = $d; break }
            $parent = [System.IO.Path]::GetDirectoryName($d)
            if ($parent -eq $d) { break }
            $d = $parent
        }
        $joined = if ($Path -match '^[\\/]') { [System.IO.Path]::GetPathRoot($base).TrimEnd('\', '/') + $Path }
            else { [System.IO.Path]::Combine($base, $Path) }
        $Path = [System.IO.Path]::GetFullPath($joined)
    }
    while ($Path.Length -gt 3 -and ($Path[-1] -eq '\' -or $Path[-1] -eq '/')) { $Path = $Path.Substring(0, $Path.Length - 1) }
    return $Path
}
$InfoBasePath = Resolve-InfoBasePath $InfoBasePath
function Resolve-WorkPath {
    # Путь файла или каталога — от рабочего каталога. Платформе уходит только абсолютный: ibcmd
    # отбрасывает ведущие «..» относительного пути и читает или пишет не там.
    # Абсолютный — как в Resolve-InfoBasePath: диск с разделителем или UNC.
    param([string]$Path)
    if (-not $Path) { return $Path }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|[\\/]{2})') {
        $cwd = (Get-Location).ProviderPath
        $joined = if ($Path -match '^[\\/]') { [System.IO.Path]::GetPathRoot($cwd).TrimEnd('\', '/') + $Path }
            else { [System.IO.Path]::Combine($cwd, $Path) }
        $Path = [System.IO.Path]::GetFullPath($joined)
    }
    while ($Path.Length -gt 3 -and ($Path[-1] -eq '\' -or $Path[-1] -eq '/')) { $Path = $Path.Substring(0, $Path.Length - 1) }
    return $Path
}
$SourceFile = ConvertTo-CleanPath $SourceFile '-SourceFile'
$SourceFile = Resolve-WorkPath $SourceFile
$OutputFile = ConvertTo-CleanPath $OutputFile '-OutputFile'
$OutputFile = Resolve-WorkPath $OutputFile
$ConfigSrc = ConvertTo-CleanPath $ConfigSrc '-ConfigSrc'
$ConfigSrc = Resolve-WorkPath $ConfigSrc

function Assert-InfoBaseExists {
    # These skills work on a ready infobase. Saying so up front beats the platform's
    # "Неверные или отсутствующие параметры соединения" after a launch.
    param([string]$Path)
    if (-not $Path) { return }
    if (-not (Test-Path (Join-Path $Path "1Cv8.1CD"))) {
        Write-Host "Error: information base not found at $Path (no 1Cv8.1CD)" -ForegroundColor Red
        exit 1
    }
}

Assert-InfoBaseExists $InfoBasePath

# --- Запись базы в .v8-project.json ---
# Модель не передаёт ни путь к платформе конкретной базы, ни реквизиты хранилища: скрипт
# сопоставляет параметры соединения с записью в databases[] и берёт их оттуда. Тот же приём,
# что в cf-edit.ps1 (сопоставление по configSrc).
function Find-V8Project([string]$startDir) {
	$d = $startDir
	for ($i = 0; $i -lt 20 -and $d; $i++) {
		$pj = Join-Path $d ".v8-project.json"
		if (Test-Path $pj) { return $pj }
		$parent = [System.IO.Path]::GetDirectoryName($d)
		if ($parent -eq $d) { break }
		$d = $parent
	}
	return $null
}
function Test-SamePath {
    param([string]$A, [string]$B)
    if (-not $A -or -not $B) { return $false }
    try {
        $na = [System.IO.Path]::GetFullPath($A).TrimEnd('\', '/')
        $nb = [System.IO.Path]::GetFullPath($B).TrimEnd('\', '/')
        return $na.Equals($nb, [System.StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}
function Find-ProjectDatabase {
    # Запись базы в реестре, соответствующая переданному соединению. $null, если не найдена.
    $pf = Find-V8Project (Get-Location).ProviderPath
    if (-not $pf) { return $null }
    try { $proj = Get-Content $pf -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
    if (-not $proj.databases) { return $null }
    foreach ($db in $proj.databases) {
        if ($InfoBasePath -and $db.path) {
            try { $dbPath = [System.IO.Path]::Combine((Split-Path $pf -Parent), $db.path) } catch { $dbPath = $null }
            if ($dbPath -and (Test-SamePath $dbPath $InfoBasePath)) { return $db }
        }
        if ($InfoBaseServer -and $InfoBaseRef -and $db.server -and $db.ref) {
            if ($db.server.Equals($InfoBaseServer, [System.StringComparison]::OrdinalIgnoreCase) -and
                $db.ref.Equals($InfoBaseRef, [System.StringComparison]::OrdinalIgnoreCase)) { return $db }
        }
    }
    return $null
}

# --- Resolve V8Path ---
function Find-ProjectV8Path {
    # v8path записи базы сильнее корневого: в одном проекте базы живут на разных версиях
    # платформы, а версию формата выгрузки задаёт та платформа, которая выгружает.
    $dbRec = Find-ProjectDatabase
    if ($dbRec -and $dbRec.v8path) { return [string]$dbRec.v8path }
    $dir = (Get-Location).ProviderPath
    while ($dir) {
        $pf = Join-Path $dir ".v8-project.json"
        if (Test-Path $pf) {
            try {
                $j = Get-Content $pf -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($j.v8path) { return [string]$j.v8path }
            } catch {}
            return $null
        }
        $parent = Split-Path $dir -Parent
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    return $null
}

function Test-SecureCommandLine {
    # Опция проекта: передавать командную строку 1cv8 через /@-файл, чтобы пароль не попадал
    # в argv. Порядок: databases[].secureCommandLine, затем корень, затем false. Только
    # JSON-bool: строка "false" и числа отвергаются — иначе bool("false") в py дал бы true.
    $pf = Find-V8Project (Get-Location).ProviderPath
    if (-not $pf) { return $false }
    try { $proj = Get-Content $pf -Raw -Encoding UTF8 | ConvertFrom-Json } catch {
        Write-Host "Error: cannot parse ${pf}: $($_.Exception.Message)" -ForegroundColor Red
        exit 1
    }
    $db = Find-ProjectDatabase
    if ($db -and $db.PSObject.Properties.Name -contains 'secureCommandLine') {
        $v = $db.secureCommandLine
        if ($v -is [bool]) { return $v }
        Write-Host "Error: secureCommandLine in databases[] must be a JSON boolean (true/false), got: $v" -ForegroundColor Red
        exit 1
    }
    if ($proj.PSObject.Properties.Name -contains 'secureCommandLine') {
        $v = $proj.secureCommandLine
        if ($v -is [bool]) { return $v }
        Write-Host "Error: secureCommandLine in ${pf} must be a JSON boolean (true/false), got: $v" -ForegroundColor Red
        exit 1
    }
    return $false
}

function Build-PlatformLaunch {
    # План запуска: что печатать, что запускать, какой файл убирать. Secure (только 1cv8):
    # вся команда — одной строкой в /@-файл в приватном каталоге temp; иначе аргументы
    # запускаются как есть. «Running:» в обоих случаях — маскированная проекция.
    param(
        [string]$PlatformPath,
        [string[]]$Arguments,
        [string]$Engine,
        [bool]$Secure
    )
    $projection = (Format-ArgsForDisplay $Arguments $Engine) -join ' '
    if (-not $Secure) {
        return [pscustomobject]@{ Arguments = $Arguments; Display = $projection; CommandFile = $null; Projection = $null }
    }
    if ($Engine -ne '1cv8') {
        Write-Host "Error: secureCommandLine is supported for 1cv8 only (ibcmd has no parameter-file mode)" -ForegroundColor Red
        exit 1
    }
    $line = $Arguments -join ' '
    if (-not $line) {
        Write-Host "Error: empty platform command" -ForegroundColor Red
        exit 1
    }
    if ($line.IndexOf([char]13) -ge 0 -or $line.IndexOf([char]10) -ge 0 -or $line.IndexOf([char]0) -ge 0) {
        Write-Host "Error: the platform command contains a line break or NUL; a /@ file is one line. Disable secureCommandLine for this base." -ForegroundColor Red
        exit 1
    }
    $dir = Join-Path ([IO.Path]::GetTempPath()) ("1c-secure-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    try {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            [System.Security.Principal.WindowsIdentity]::GetCurrent().User,
            'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
        Set-Acl -Path $dir -AclObject $acl
        $ansi = [System.Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage
        if ($ansi -eq 65001) {
            $enc = New-Object System.Text.UTF8Encoding($false, $true)
        } else {
            $enc = [System.Text.Encoding]::GetEncoding(
                $ansi,
                [System.Text.EncoderFallback]::ExceptionFallback,
                [System.Text.DecoderFallback]::ExceptionFallback)
        }
        $file = Join-Path $dir 'command.txt'
        [System.IO.File]::WriteAllText($file, $line, $enc)
        if ([System.IO.File]::ReadAllText($file, $enc) -ne $line) {
            throw "read-back differs from the command built"
        }
    } catch {
        Remove-Item -Recurse -Force $dir -ErrorAction SilentlyContinue
        Write-Host "Error: cannot prepare the /@ file: $($_.Exception.Message). It is written in the system ANSI codepage on Windows, so a password, path or comment outside it cannot be used. Disable secureCommandLine for this base or change the value." -ForegroundColor Red
        exit 1
    }
    $token = '/@"' + $file + '"'
    return [pscustomobject]@{ Arguments = @($token); Display = $token; CommandFile = $file; Projection = $projection }
}

function Remove-PlatformLaunch {
    # Уборка /@-файла сразу после выхода платформы (синхронные навыки).
    param($Plan)
    if (-not $Plan -or -not $Plan.CommandFile) { return }
    try { Remove-Item -Recurse -Force (Split-Path $Plan.CommandFile -Parent) -ErrorAction SilentlyContinue } catch {}
}

if (-not $V8Path) {
    $V8Path = Find-ProjectV8Path
}
if (-not $V8Path) {
    $found = Get-ChildItem @("C:\Program Files\1cv8\*\bin\1cv8.exe", "C:\Program Files (x86)\1cv8\*\bin\1cv8.exe") -ErrorAction SilentlyContinue |
        Sort-Object { try { [version]$_.Directory.Parent.Name } catch { [version]"0.0" } } -Descending |
        Select-Object -First 1
    if ($found) {
        $V8Path = $found.FullName
        Write-Host "Auto-selected platform $($found.Directory.Parent.Name): $V8Path" -ForegroundColor Yellow
    } else {
        Write-Host "Error: 1C executable not found. Specify -V8Path" -ForegroundColor Red
        exit 1
    }
}
if (Test-Path $V8Path -PathType Container) {
    $V8Path = Join-Path $V8Path "1cv8.exe"
}

if (-not (Test-Path $V8Path)) {
    Write-Host "Error: 1C executable not found at $V8Path" -ForegroundColor Red
    exit 1
}

# --- Detect engine (ibcmd vs 1cv8) by exe name ---
function ConvertFrom-PlatformBytes {
    # ibcmd writes UTF-8 (checked on 8.3.24, 8.3.27, 8.5), a crashing 1cv8 may still emit
    # OEM text. Decode strictly as UTF-8 and fall back to cp866 on invalid bytes — guessing
    # one of them outright mangles Cyrillic.
    param([byte[]]$Bytes)
    if (-not $Bytes -or $Bytes.Length -eq 0) { return '' }
    try {
        $strict = New-Object System.Text.UTF8Encoding($false, $true)
        return $strict.GetString($Bytes)
    } catch {
        return [System.Text.Encoding]::GetEncoding(866).GetString($Bytes)
    }
}

function Initialize-PlatformProcess {
    # Process.Start hands the child EVERY inheritable handle we hold, not only the pipes made
    # for it, and PowerShell keeps copies of its own stdout among them. A process the platform
    # leaves behind (crashpad_handler on 8.5) would then hold our caller's pipe open long after
    # we exit, and the caller hangs. PlatformProcess starts the platform the way Python does:
    # with an explicit list of the three handles it may inherit. Compiled once per run; if the
    # compiler is unavailable, $false sends the caller back to Process.Start.
    if ($null -ne $script:platformProcessReady) { return $script:platformProcessReady }
    $script:platformProcessReady = $false
    try {
        Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

public static class PlatformProcess {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO {
        public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct STARTUPINFOEX { public STARTUPINFO StartupInfo; public IntPtr lpAttributeList; }
    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }
    [StructLayout(LayoutKind.Sequential)]
    struct SECURITY_ATTRIBUTES { public int nLength; public IntPtr lpSecurityDescriptor; public bool bInheritHandle; }

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CreatePipe(out IntPtr read, out IntPtr write, ref SECURITY_ATTRIBUTES sa, int size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr h, int mask, int flags);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(IntPtr list, int flags, IntPtr attr, IntPtr value, IntPtr size, IntPtr prev, IntPtr retSize);
    [DllImport("kernel32.dll")]
    static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool CreateProcess(string app, StringBuilder cmd, IntPtr pa, IntPtr ta, bool inherit, int flags, IntPtr env, string cwd, ref STARTUPINFOEX si, out PROCESS_INFORMATION pi);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern int WaitForSingleObject(IntPtr h, int ms);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr h, out int code);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr h);

    const int HANDLE_FLAG_INHERIT = 1;
    const int STARTF_USESTDHANDLES = 0x100;
    const int EXTENDED_STARTUPINFO_PRESENT = 0x80000;
    const int CREATE_NO_WINDOW = 0x8000000;
    static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x20002;

    // Runs "exe" arguments with stdin at EOF and both output pipes captured. Waits for the
    // process itself, then gives the readers drainMs to collect what is already buffered.
    public static int Run(string exe, string arguments, int drainMs, out byte[] stdout, out byte[] stderr) {
        var sa = new SECURITY_ATTRIBUTES();
        sa.nLength = Marshal.SizeOf(sa);
        sa.bInheritHandle = true;
        IntPtr inR = IntPtr.Zero, inW = IntPtr.Zero, outR = IntPtr.Zero, outW = IntPtr.Zero, errR = IntPtr.Zero, errW = IntPtr.Zero;
        IntPtr attrs = IntPtr.Zero, handles = IntPtr.Zero;
        bool attrsReady = false, started = false;
        var pi = new PROCESS_INFORMATION();
        try {
            if (!CreatePipe(out inR, out inW, ref sa, 0) || !CreatePipe(out outR, out outW, ref sa, 0)
                || !CreatePipe(out errR, out errW, ref sa, 0)) throw new Win32Exception();
            // Our ends of the pipes stay with us
            SetHandleInformation(inW, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(outR, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(errR, HANDLE_FLAG_INHERIT, 0);

            var size = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
            attrs = Marshal.AllocHGlobal(size);
            if (!InitializeProcThreadAttributeList(attrs, 1, 0, ref size)) throw new Win32Exception();
            attrsReady = true;
            handles = Marshal.AllocHGlobal(3 * IntPtr.Size);
            Marshal.WriteIntPtr(handles, 0, inR);
            Marshal.WriteIntPtr(handles, IntPtr.Size, outW);
            Marshal.WriteIntPtr(handles, 2 * IntPtr.Size, errW);
            if (!UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                (IntPtr)(3 * IntPtr.Size), IntPtr.Zero, IntPtr.Zero)) throw new Win32Exception();

            var si = new STARTUPINFOEX();
            si.StartupInfo.cb = Marshal.SizeOf(si);
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
            si.StartupInfo.hStdInput = inR;
            si.StartupInfo.hStdOutput = outW;
            si.StartupInfo.hStdError = errW;
            si.lpAttributeList = attrs;
            // Same command line as Process.Start builds: quoted program (left as is if already
            // quoted), then the arguments
            var program = exe.Length > 1 && exe[0] == '"' && exe[exe.Length - 1] == '"' ? exe : "\"" + exe + "\"";
            var cmd = new StringBuilder(program + (string.IsNullOrEmpty(arguments) ? "" : " " + arguments));
            if (!CreateProcess(null, cmd, IntPtr.Zero, IntPtr.Zero, true,
                EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW, IntPtr.Zero, null, ref si, out pi)) {
                // System messages for a bad executable carry a %1 placeholder for its name
                var e = new Win32Exception();
                throw new Win32Exception(e.NativeErrorCode, e.Message.Replace("%1", exe));
            }
            started = true;
        } finally {
            // The child's ends are its own now; closing stdin's write end gives it EOF
            foreach (var h in new[] { inR, outW, errW, inW }) if (h != IntPtr.Zero) CloseHandle(h);
            if (!started) {
                if (outR != IntPtr.Zero) CloseHandle(outR);
                if (errR != IntPtr.Zero) CloseHandle(errR);
            }
            if (attrsReady) DeleteProcThreadAttributeList(attrs);
            if (attrs != IntPtr.Zero) Marshal.FreeHGlobal(attrs);
            if (handles != IntPtr.Zero) Marshal.FreeHGlobal(handles);
        }
        CloseHandle(pi.hThread);

        var outBuf = new MemoryStream();
        var errBuf = new MemoryStream();
        var readers = new[] { Drain(outR, outBuf), Drain(errR, errBuf) };
        int code;
        try {
            WaitForSingleObject(pi.hProcess, -1);
            if (!GetExitCodeProcess(pi.hProcess, out code)) throw new Win32Exception();
        } finally {
            CloseHandle(pi.hProcess);
        }
        var deadline = DateTime.UtcNow.AddMilliseconds(drainMs);
        foreach (var t in readers) t.Join(Math.Max(0, (int)(deadline - DateTime.UtcNow).TotalMilliseconds));
        lock (outBuf) stdout = outBuf.ToArray();
        lock (errBuf) stderr = errBuf.ToArray();
        return code;
    }

    // Reads in chunks: a held pipe never reaches EOF, so whatever arrived must already be in buf
    static Thread Drain(IntPtr handle, MemoryStream buf) {
        var t = new Thread(() => {
            try {
                using (var fs = new FileStream(new SafeFileHandle(handle, true), FileAccess.Read, 4096, false)) {
                    var chunk = new byte[65536];
                    int n;
                    while ((n = fs.Read(chunk, 0, chunk.Length)) > 0) lock (buf) buf.Write(chunk, 0, n);
                }
            } catch (Exception) { }   // anything escaping a background thread kills powershell
        });
        t.IsBackground = true;
        t.Start();
        return t;
    }
}
'@
        $script:platformProcessReady = $true
    } catch { }
    return $script:platformProcessReady
}

function Invoke-PlatformProcess {
    # Run the platform non-interactively and capture its console output. A closed stdin pipe
    # (EOF) makes an auth prompt fast-fail instead of hanging; capturing keeps the child's
    # text out of our stream until we print it labelled (and out of the wrong encoding).
    # Returns @{ Output; ExitCode }.
    #
    # Quoting differs by engine, so the caller says which it built:
    #   ibcmd    — tokens are bare (--db-path=C:\a b), the whole token gets quoted here;
    #   1cv8     — -PreQuoted: the caller already put quotes inside the token (File="C:\a b"),
    #              which is where 1C's own parser expects them; quoting again breaks the value.
    param([string]$Exe, [string[]]$ProcArgs, [switch]$PreQuoted)
    $arguments = if ($PreQuoted) {
        $ProcArgs -join ' '
    } else {
        ($ProcArgs | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }) -join ' '
    }
    # Wait for the process, not for EOF: a child it leaves behind (crashpad_handler on 8.5)
    # inherits the pipes and keeps them open. By the time the platform exits, what it wrote
    # is already buffered and drains at once; the 1 s only covers a held pipe.
    if (Initialize-PlatformProcess) {
        $outBytes = $null
        $errBytes = $null
        $code = [PlatformProcess]::Run($Exe, $arguments, 1000, [ref]$outBytes, [ref]$errBytes)
    } else {
        # No compiler: Process.Start leaks our handles to the platform, but we still never
        # hang on a held pipe ourselves.
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $Exe
        $psi.Arguments = $arguments
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $p = [System.Diagnostics.Process]::Start($psi)
        $p.StandardInput.Close()
        # Both streams are drained in parallel: reading them one after another deadlocks
        # as soon as the other one fills its pipe buffer.
        $errMs = New-Object System.IO.MemoryStream
        $errTask = $p.StandardError.BaseStream.CopyToAsync($errMs)
        $outMs = New-Object System.IO.MemoryStream
        $outTask = $p.StandardOutput.BaseStream.CopyToAsync($outMs)
        $p.WaitForExit()
        [void][System.Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 1000)
        $outBytes = $outMs.ToArray()
        $errBytes = $errMs.ToArray()
        $code = $p.ExitCode
    }
    $out = ConvertFrom-PlatformBytes $outBytes
    $err = ConvertFrom-PlatformBytes $errBytes
    if ($err) { $out += $err }
    return [pscustomobject]@{ Output = $out; ExitCode = $code }
}

function Write-PlatformOutput {
    # Print what the platform wrote to the console as its own labelled block. Silence stays
    # silent: in batch mode 1cv8 reports through /Out and prints nothing here.
    param([string]$Text)
    if (-not $Text) { return }
    $t = $Text.TrimEnd()
    if (-not $t) { return }
    $limit = 65536
    if ($t.Length -gt $limit) {
        $t = "[... обрезано, показаны последние $limit символов ...]`r`n" + $t.Substring($t.Length - $limit)
    }
    Write-Host "--- Вывод платформы ---"
    Write-Host $t
    Write-Host "--- End ---"
}


function Test-OutputNonEmpty {
    # Postcondition: the platform must have produced a non-empty output file.
    # Exit code 0 without it (broken/headless env) is a false success — reject it.
    param([string]$Path)
    return (Test-Path $Path -PathType Leaf) -and ((Get-Item $Path -ErrorAction SilentlyContinue).Length -gt 0)
}

# --- Проверка исходников платформой ---
# Сборка .epf/.erf ничего не проверяет: /LoadExternalDataProcessorOrReportFromFiles упаковывает XML
# и модули не компилирует, поэтому сломанный модуль доезжает до пользователя и падает при открытии
# обработки. Прямой команды «проверь внешнюю обработку» у платформы нет, но объект КОНФИГУРАЦИИ она
# проверяет — поэтому обработка кладётся в конфигурацию временной базы (stub-db-create
# -EmbedSourceFile) и спрашивается штатной /CheckConfig.
#
# Запуск отдельный и только через 1cv8: у ibcmd такой команды нет, а в одной командной строке
# DESIGNER выполняет лишь последнюю пакетную команду.
function Get-CheckFlags {
	param([string[]]$Checks, [string[]]$Contexts)
	$flags = @()
	if ($Checks -contains 'modules') { foreach ($c in $Contexts) { $flags += "-$c" } }
	if ($Checks -contains 'handlers') { $flags += '-HandlersExistence' }
	if ($Checks -contains 'unreferenced') { $flags += '-UnreferenceProcedures' }
	if ($Checks -contains 'empty-handlers') { $flags += '-EmptyHandlers' }
	if ($Checks -contains 'config') { $flags += '-ConfigLogIntegrity', '-IncorrectReferences' }
	return $flags
}

# Платформа называет объект своим именем внутри конфигурации; модели нужен путь к исходнику.
# Путь СКЛЕИВАЕТСЯ по конвенции выгрузки, поэтому возвращается только существующий файл:
# выдуманный путь хуже отсутствующего — модель пойдёт открывать файл, которого нет.
function Resolve-SourcePath {
	param([string]$Line, [string]$SourceDir)
	$candidate = $null
	$m = [regex]::Match($Line, '(?:Обработка|Отчет|DataProcessor|Report)\.([^.]+)\.(?:Форма|Form)\.([^.]+)\.')
	if ($m.Success) { $candidate = (Join-Path $SourceDir (Join-Path $m.Groups[1].Value (Join-Path "Forms" (Join-Path $m.Groups[2].Value "Ext\Form\Module.bsl")))) }
	if (-not $candidate) {
		$m = [regex]::Match($Line, '(?:Обработка|Отчет|DataProcessor|Report)\.([^.]+)\.(МодульОбъекта|ObjectModule)')
		if ($m.Success) { $candidate = (Join-Path $SourceDir (Join-Path $m.Groups[1].Value "Ext\ObjectModule.bsl")) }
	}
	if (-not $candidate) {
		$m = [regex]::Match($Line, '(?:Обработка|Отчет|DataProcessor|Report)\.([^.]+)\.(МодульМенеджера|ManagerModule)')
		if ($m.Success) { $candidate = (Join-Path $SourceDir (Join-Path $m.Groups[1].Value "Ext\ManagerModule.bsl")) }
	}
	if ($candidate -and (Test-Path $candidate -PathType Leaf)) { return $candidate }
	return $null
}

# «Переменная не определена (X)» при обращении X.… — чаще всего общий модуль конфигурации, которого
# проверке не показали. Платформа печатает строку кода следующей строкой лога с меткой <<?>> перед X.
# Подсказка одна на имя; сама ошибка остаётся ошибкой.
function Get-UndefinedModuleHint {
	param([string]$Line, [string]$CodeLine, $Hinted)
	$m = [regex]::Match($Line, 'Переменная не определена \(([^)]+)\)')
	if (-not $m.Success) { return $null }
	$name = $m.Groups[1].Value
	if (-not [regex]::IsMatch($CodeLine, '<<\?>>\s*' + [regex]::Escape($name) + '\s*\.')) { return $null }
	if (-not $Hinted.Add($name)) { return $null }
	if (-not $checkConfigSrc) { return "похоже на общий модуль конфигурации — выгрузка конфигурации проверке не передана" }
	$cmDir = Join-Path $checkConfigSrc "CommonModules"
	$inCfg = (Test-Path -LiteralPath $cmDir -PathType Container) -and
		@(Get-ChildItem -LiteralPath $cmDir -Filter "*.xml" -File | Where-Object { $_.BaseName.Equals($name, [StringComparison]::OrdinalIgnoreCase) }).Count -gt 0
	if ($inCfg) { return "общий модуль $name есть в configSrc, но недоступен в контексте проверки (см. «Проверка: …» в строке выше)" }
	return "общего модуля $name нет в configSrc ($checkConfigSrc)"
}

# $true, если платформа нашла проблемы — вызывающий не собирает артефакт.
function Invoke-SourceCheck {
	param([string]$Exe, [string]$BasePath, [string[]]$Flags, [string]$SourceDir, [string[]]$ExtraArgs)
	$exeDir = Split-Path $Exe -Parent
	$exeLeaf = Split-Path $Exe -Leaf
	$v8 = if ($exeLeaf -match '^ibcmd') { Join-Path $exeDir ("1cv8" + [System.IO.Path]::GetExtension($Exe)) } else { $Exe }
	if (-not (Test-Path $v8)) {
		Write-Host "[note] source check skipped: 1cv8 not found at $v8" -ForegroundColor Yellow
		return $false
	}
	$dir = Join-Path ([IO.Path]::GetTempPath()) "epf_check_$(Get-Random)"
	New-Item -ItemType Directory -Path $dir -Force | Out-Null
	try {
		$outFile = Join-Path $dir "check_log.txt"
		$a = @("DESIGNER", "/F", "`"$BasePath`"", "/CheckConfig") + $Flags + @("/Out", "`"$outFile`"", "/DisableStartupDialogs") + @($ExtraArgs | ForEach-Object { ConvertTo-QuotedIfNeeded $_ })
		Write-Host "Running: 1cv8.exe $((Format-ArgsForDisplay $a '1cv8') -join ' ')"
		$res = Invoke-PlatformProcess $v8 $a -PreQuoted
		$lines = @()
		if (Test-Path $outFile) {
			$raw = Get-Content $outFile -Raw -ErrorAction SilentlyContinue
			if ($raw) { $lines = @($raw -split "`r?`n" | Where-Object { $_.Trim() -ne '' }) }
		}
		# Платформа отвечает 101 на найденные проблемы; «Ошибок не обнаружено» приходит с кодом 0.
		if ($res.ExitCode -eq 0) { return $false }
		Write-Host "Error: платформа нашла проблемы в исходниках — сборка отменена" -ForegroundColor Red
		# Пустой лог при ненулевом коде — отказ не по находкам (база занята, нет лицензии); молчать нельзя.
		if ($lines.Count -eq 0) { Write-Host "  платформа вернула код $($res.ExitCode) без сообщений" -ForegroundColor Red }
		$hinted = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
		for ($i = 0; $i -lt $lines.Count; $i++) {
			$l = $lines[$i]
			Write-Host "  $($l.TrimEnd())" -ForegroundColor Red
			$srcPath = Resolve-SourcePath $l $SourceDir
			if ($srcPath) { Write-Host "    -> $srcPath" -ForegroundColor Red }
			# Подсказка — под строкой кода, которую платформа печатает следом за ошибкой.
			$hint = if ($i -gt 0) { Get-UndefinedModuleHint $lines[$i - 1] $l $hinted } else { $null }
			if ($hint) { Write-Host "    [hint] $hint" -ForegroundColor Yellow }
		}
		if ($hinted.Count -gt 0 -and -not $checkConfigSrc) {
			Write-Host "[hint] Общие модули конфигурации проверке не видны: $(@($hinted) -join ', ')." -ForegroundColor Yellow
			Write-Host "       Укажите -ConfigSrc (каталог выгрузки конфигурации) или базу с configSrc в .v8-project.json; либо соберите без проверки: -Checks off" -ForegroundColor Yellow
		}
		return $true
	} finally {
		if ($dir -and (Test-Path $dir)) { Remove-Item -Path $dir -Recurse -Force -ErrorAction SilentlyContinue }
	}
}

# Проверять ли исходники: -Checks off сильнее настройки проекта externalCheck.
function Get-SourceCheckList {
	param([string]$Checks)
	$known = @('modules', 'handlers', 'unreferenced', 'empty-handlers', 'config')
	if ($Checks) {
		$list = @($Checks -split ',' | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ })
		if ($list -contains 'off') { return @() }
		foreach ($c in $list) {
			if ($known -notcontains $c) {
				Write-Host "Error: unknown check '$c' (expected: $($known -join ', ') or off)" -ForegroundColor Red
				exit 1
			}
		}
		return $list
	}
	$pf = Find-V8Project (Get-Location).ProviderPath
	if ($pf) {
		try {
			$proj = Get-Content $pf -Raw -Encoding UTF8 | ConvertFrom-Json
			if ($null -ne $proj.externalCheck -and -not [bool]$proj.externalCheck) { return @() }
		} catch {}
	}
	return @('modules', 'handlers')
}


$engine = if ((Split-Path $V8Path -Leaf) -match '^ibcmd') { "ibcmd" } else { "1cv8" }

# --- Secure command line (opt-in, 1cv8 only) ---
$secure = Test-SecureCommandLine
if ($secure -and $engine -ne '1cv8') {
    Write-Host "Error: secureCommandLine is supported for 1cv8 only (ibcmd has no parameter-file mode)" -ForegroundColor Red
    exit 1
}

# --- Resolve additional arguments for the selected engine ---
$argHints = @{ '/F' = '-InfoBasePath'; '/S' = '-InfoBaseServer + -InfoBaseRef'; '/N' = '-UserName'; '/P' = '-Password'; '--db-path' = '-InfoBasePath'; '--user' = '-UserName'; '--password' = '-Password' }
$extraArgs = @(Resolve-ExtraArgs $engine $AdditionalV8Arguments $AdditionalIbcmdArguments $argHints)
if ($engine -eq "ibcmd" -and $InfoBaseServer -and $InfoBaseRef) {
    Write-Host "Error: ibcmd supports file infobases only (use -InfoBasePath or omit for stub)" -ForegroundColor Red
    exit 1
}

# --- Что проверяем в исходниках перед сборкой ---
$checkList = @(Get-SourceCheckList $Checks)
$contextList = @()
if ($Context) { $contextList = @($Context -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
if ($contextList.Count -eq 0) { $contextList = @('ThinClient', 'Server') }
elseif ($checkList.Count -gt 0 -and $checkList -notcontains 'modules') {
    Write-Host "Error: -Context задан, но в -Checks нет modules — контексты относятся только к ней" -ForegroundColor Red
    exit 1
}
$sourceDir = Split-Path $SourceFile -Parent
# Запросный список проверочная копия проверяет запросом-константой, а без базы запрос сверить не с чем
$objectSrcDir = Join-Path $sourceDir ([IO.Path]::GetFileNameWithoutExtension($SourceFile))
$manualQueryLists = @()
if (Test-Path -LiteralPath $objectSrcDir -PathType Container) {
    foreach ($ff in (Get-ChildItem -LiteralPath $objectSrcDir -Filter "Form.xml" -Recurse -File)) {
        foreach ($m in [regex]::Matches([System.IO.File]::ReadAllText($ff.FullName, [System.Text.Encoding]::UTF8), '(?s)<Attribute name="([^"]+)"(?:(?!</Attribute>).)*?<ManualQuery>true</ManualQuery>')) { $manualQueryLists += $m.Groups[1].Value }
    }
}

function Write-ManualQueryHint([string]$PlatformText) {
    if (-not $autoCreatedBase -or $manualQueryLists.Count -eq 0 -or -not $PlatformText) { return }
    $listError = $PlatformText -match 'Неверно указана главная таблица'
    foreach ($n in $manualQueryLists) { if ($PlatformText.Contains("Неверный путь к данным: `"$n.")) { $listError = $true } }
    if ($listError) { Write-Host "[note] A form with a manual-query dynamic list cannot be built without an infobase: specify the database" -ForegroundColor Yellow }
}

# Выгрузка целевой конфигурации для проверки: явный -ConfigSrc, иначе configSrc базы из реестра.
# Без неё обращения к общим модулям конфигурации проверка считает неопределёнными переменными.
function Resolve-ConfigSrc {
    if ($ConfigSrc) {
        if (-not (Test-Path -LiteralPath $ConfigSrc -PathType Container)) {
            Write-Host "Error: -ConfigSrc not found: $ConfigSrc" -ForegroundColor Red
            exit 1
        }
        return (Resolve-Path -LiteralPath $ConfigSrc).ProviderPath
    }
    $db = Find-ProjectDatabase
    if (-not $db -or -not $db.configSrc) { return $null }
    $p = [string]$db.configSrc
    if (-not [System.IO.Path]::IsPathRooted($p)) {
        $pf = Find-V8Project (Get-Location).ProviderPath
        $p = Join-Path (Split-Path $pf -Parent) $p
    }
    if (-not (Test-Path -LiteralPath $p -PathType Container)) {
        Write-Host "WARNING: configSrc базы не найден: $p — общие модули конфигурации проверке недоступны" -ForegroundColor Yellow
        return $null
    }
    return $p
}
$checkConfigSrc = if ($checkList.Count -gt 0) { Resolve-ConfigSrc } else { $null }

function New-StubBase {
    # Стаб запускает свои процессы платформы (CREATEINFOBASE, LoadConfigFromFiles, UpdateDBCfg) —
    # им нужны те же дополнительные аргументы, что и сборке. Передаются только явные: файл проекта
    # стаб читает сам. Вызов через -Command, не -File: -File берёт хвост буквально, и массивный
    # параметр пришёл бы одним склеенным токеном.
    param([string]$BasePath, [switch]$Embed)
    $stubScript = Join-Path $PSScriptRoot "stub-db-create.ps1"
    $q = { param($s) "'" + ($s -replace "'", "''") + "'" }
    $stubCmd = "& $(& $q $stubScript) -SourceDir $(& $q $sourceDir) -V8Path $(& $q $V8Path) -TempBasePath $(& $q $BasePath)"
    if ($Embed) { $stubCmd += " -EmbedSourceFile $(& $q $SourceFile)" }
    if ($Embed -and $checkConfigSrc) { $stubCmd += " -ConfigSrc $(& $q $checkConfigSrc)" }
    if ($AdditionalV8Arguments.Count -gt 0) {
        $stubCmd += " -AdditionalV8Arguments " + (($AdditionalV8Arguments | ForEach-Object { & $q $_ }) -join ',')
    }
    if ($AdditionalIbcmdArguments.Count -gt 0) {
        $stubCmd += " -AdditionalIbcmdArguments " + (($AdditionalIbcmdArguments | ForEach-Object { & $q $_ }) -join ',')
    }
    # Wait for the stub itself, not -Wait: that one waits for the whole process tree, and a
    # child the platform leaves behind (crashpad_handler on 8.5) would hold us. Touching
    # Handle keeps the exit code readable after the process is gone.
    $p = Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile -Command `"$stubCmd`"" -NoNewWindow -PassThru
    $null = $p.Handle
    $p.WaitForExit()
    return $p.ExitCode
}

# --- Auto-create stub database if no connection specified ---
$autoCreatedBase = $null
$checkBase = $null
$checkBasePath = $null
if (-not $InfoBasePath -and (-not $InfoBaseServer -or -not $InfoBaseRef)) {
    $autoBasePath = Join-Path ([IO.Path]::GetTempPath()) "epf_stub_db_$(Get-Random)"
    Write-Host "No database specified. Creating temporary stub database..."
    if ((New-StubBase $autoBasePath -Embed:($checkList.Count -gt 0)) -ne 0) {
        # С внедрённой обработкой база падает прежде всего из-за самих исходников
        # (пример: DefaultForm на несуществующую форму) — говорить про базу значит увести не туда.
        if ($checkList.Count -gt 0) {
            Write-Host "Error: платформа не приняла исходники при подготовке проверки — сборка отменена" -ForegroundColor Red
            Write-Host "  сообщение платформы выше; имя объекта в нём конфигурационное: DataProcessor/Report = проверяемая внешняя обработка/отчёт" -ForegroundColor Red
        } else {
            Write-Host "Error: failed to create stub database" -ForegroundColor Red
        }
        exit 1
    }
    $InfoBasePath = $autoBasePath
    $autoCreatedBase = $autoBasePath
    if ($checkList.Count -gt 0) { $checkBasePath = $autoBasePath }
} elseif ($checkList.Count -gt 0) {
    # Базу указали снаружи: класть проверяемую обработку в чужую конфигурацию нельзя, поэтому под
    # проверку поднимается своя временная база, а сборка идёт на указанной.
    $checkBase = Join-Path ([IO.Path]::GetTempPath()) "epf_check_db_$(Get-Random)"
    Write-Host "Creating temporary database for the source check..."
    if ((New-StubBase $checkBase -Embed) -ne 0) {
        Write-Host "Error: платформа не приняла исходники при подготовке проверки — сборка отменена" -ForegroundColor Red
        Write-Host "  сообщение платформы выше; имя объекта в нём конфигурационное: DataProcessor/Report = проверяемая внешняя обработка/отчёт" -ForegroundColor Red
        exit 1
    }
    $checkBasePath = $checkBase
}

# --- Validate source file ---
if (-not (Test-Path $SourceFile)) {
    Write-Host "Error: source file not found: $SourceFile" -ForegroundColor Red
    exit 1
}

# --- Проверка исходников платформой: сломанный .epf до пользователя доезжать не должен ---
if ($checkList.Count -gt 0 -and $checkBasePath) {
    # Проверку ведёт 1cv8, поэтому ibcmd-шные дополнительные аргументы ей не отдаём.
    $checkExtra = if ($engine -eq "ibcmd") { @() } else { $extraArgs }
    $found = Invoke-SourceCheck $V8Path $checkBasePath (Get-CheckFlags $checkList $contextList) $sourceDir $checkExtra
    if ($found) {
        if ($autoCreatedBase -and (Test-Path $autoCreatedBase)) { Remove-Item -Path $autoCreatedBase -Recurse -Force -ErrorAction SilentlyContinue }
        if ($checkBase -and (Test-Path $checkBase)) { Remove-Item -Path $checkBase -Recurse -Force -ErrorAction SilentlyContinue }
        exit 1
    }
}

# --- Ensure output directory exists ---
$outDir = Split-Path $OutputFile -Parent
if ($outDir -and -not (Test-Path $outDir)) {
    New-Item -ItemType Directory -Path $outDir -Force | Out-Null
}

# --- Temp dir ---
$tempDir = Join-Path ([IO.Path]::GetTempPath()) "epf_build_$(Get-Random)"
New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

try {
    try {
        Assert-NoSecretReference '-UserName' $UserName
        $Password = Resolve-SecretValue $Password
    } catch {
        Write-Host "Error: $($_.Exception.Message)" -ForegroundColor Red
        exit 1
    }
    if ($engine -eq "ibcmd") {
        # --- ibcmd branch: build EPF/ERF via config import --out ---
        $srcDir = Split-Path $SourceFile -Parent
        $arguments = @("infobase", "config", "import", "$srcDir", "--out=$OutputFile", "--db-path=$InfoBasePath")
        if ($UserName) { $arguments += "--user=$UserName" }
        if ($Password) { $arguments += "--password=$Password" }
        $arguments += "--data=$tempDir"
        $arguments += $extraArgs
        Write-Host "Running: ibcmd $((Format-ArgsForDisplay $arguments $engine) -join ' ')"
        $__ib = Invoke-PlatformProcess $V8Path $arguments
        $output = $__ib.Output
        $exitCode = $__ib.ExitCode
        $outMissing = ($exitCode -eq 0) -and -not (Test-OutputNonEmpty $OutputFile)
        if ($outMissing) { $exitCode = 1 }
        if ($exitCode -eq 0) {
            Write-Host "External data processor/report built successfully: $OutputFile" -ForegroundColor Green
        } elseif ($outMissing) {
            Write-Host "Error: exit code 0 but no non-empty file at $OutputFile — build produced no output" -ForegroundColor Red
        } else {
            Write-Host "Error building external data processor/report (code: $exitCode)" -ForegroundColor Red
        }
        Write-PlatformOutput $output
        if ($exitCode -ne 0) { Write-ManualQueryHint ($output -join "`n") }
        exit $exitCode
    }

    # --- 1cv8 branch ---
    # --- Build arguments ---
    $arguments = @("DESIGNER")

    if ($InfoBaseServer -and $InfoBaseRef) {
        $arguments += "/S", "`"$InfoBaseServer/$InfoBaseRef`""
    } else {
        $arguments += "/F", "`"$InfoBasePath`""
    }

    if ($UserName) { $arguments += ("/N" + (ConvertTo-QuotedText $UserName)) }
    if ($Password) { $arguments += ("/P" + (ConvertTo-QuotedText $Password)) }

    $arguments += "/LoadExternalDataProcessorOrReportFromFiles", "`"$SourceFile`"", "`"$OutputFile`""

    # --- Output ---
    $outFile = Join-Path $tempDir "build_log.txt"
    $arguments += "/Out", "`"$outFile`""
    $arguments += "/DisableStartupDialogs"
    $arguments += @($extraArgs | ForEach-Object { ConvertTo-QuotedIfNeeded $_ })

    # --- Execute ---
    $plan = Build-PlatformLaunch -PlatformPath $V8Path -Arguments $arguments -Engine $engine -Secure $secure
    Write-Host "Running: 1cv8.exe $($plan.Display)"
    if ($plan.CommandFile) { Write-Host "Command: $($plan.Projection)" }
    try {
        $__v8 = Invoke-PlatformProcess $V8Path $plan.Arguments -PreQuoted
        $exitCode = $__v8.ExitCode
    } finally {
        Remove-PlatformLaunch $plan
    }

    # --- Result ---
    # Postcondition: exit 0 without a non-empty output file is a false success.
    $outMissing = ($exitCode -eq 0) -and -not (Test-OutputNonEmpty $OutputFile)
    if ($outMissing) { $exitCode = 1 }
    if ($exitCode -eq 0) {
        Write-Host "Build completed successfully: $OutputFile" -ForegroundColor Green
    } elseif ($outMissing) {
        Write-Host "Error: exit code 0 but no non-empty file at $OutputFile — build produced no output" -ForegroundColor Red
    } else {
        Write-Host "Error building (code: $exitCode)" -ForegroundColor Red
    }

    if (Test-Path $outFile) {
        $logContent = Get-Content $outFile -Raw -ErrorAction SilentlyContinue
        if ($logContent) {
            Write-Host "--- Log ---"
            Write-Host $logContent
            Write-Host "--- End ---"
        }
    }
    Write-PlatformOutput $__v8.Output
    if ($exitCode -ne 0) { Write-ManualQueryHint "$logContent`n$($__v8.Output -join "`n")" }

    exit $exitCode

} finally {
    if ($tempDir -and (Test-Path $tempDir)) {
        Remove-Item -Path $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($autoCreatedBase -and (Test-Path $autoCreatedBase)) {
        Remove-Item -Path $autoCreatedBase -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($checkBase -and (Test-Path $checkBase)) {
        Remove-Item -Path $checkBase -Recurse -Force -ErrorAction SilentlyContinue
    }
}
