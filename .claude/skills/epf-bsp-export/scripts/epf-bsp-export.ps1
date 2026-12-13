# epf-bsp-export v1.0 — Export BSP additional reports/data processors from the infobase
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
<#
.SYNOPSIS
    Выгрузка дополнительных отчётов и обработок БСП из базы 1С

.DESCRIPTION
    Снимает слепок подключённых дополнительных отчётов и обработок (подсистема БСП)
    из информационной базы: манифест регистраций + XML-исходники каждой обработки.
    Повторная выгрузка в тот же каталог даёт diff — видно, что изменилось в базе.

    Шаги:
      1. Собирает обработку-экспортёр из исходников src навыка (при отсутствии или
         устаревании — через навык epf-build, во временный каталог).
      2. Запускает 1С:Предприятие в пакетном режиме:
             1cv8 ENTERPRISE ... /Execute <экспортёр> /C "OUT=<временный каталог>[;ONLY_USED=0][;FILES=0]"
         Экспортёр пишет manifest.json, export.log и файлы EPF/ERF, затем завершает сеанс.
      3. Копирует manifest.json и export.log в целевой каталог.
      4. Разбирает каждый EPF/ERF в XML-исходники (навык epf-dump) в подкаталог целевого каталога.
      5. Печатает git status по целевому каталогу.

    Подключение к базе берётся из .v8-project.json проекта (+ .v8-project.local.json
    с паролем) либо из прямых параметров -InfoBase*/-UserName/-Password.
    Пароль может быть ссылкой secret://provider/ref — навык разрешит её.

.PARAMETER ProjectDir
    Каталог проекта 1С с .v8-project.json. По умолчанию текущий каталог.

.PARAMETER Database
    id / name / alias базы из .v8-project.json. По умолчанию — поле "default".

.PARAMETER TargetDir
    Куда складывать результат. По умолчанию <ProjectDir>\<processing>\addins.

.PARAMETER V8Path
    Каталог bin платформы или путь к 1cv8.exe. По умолчанию v8path из .v8-project.json,
    иначе последняя установленная платформа в Program Files.

.PARAMETER InfoBasePath, InfoBaseServer, InfoBaseRef, UserName, Password
    Прямые параметры подключения; перекрывают данные проекта.

.PARAMETER EpfPath
    Готовый EPF экспортёра. По умолчанию собирается из src навыка во временный каталог.

.PARAMETER Rebuild
    Пересобрать экспортёр перед запуском.

.PARAMETER AllPublications
    Выгружать элементы с любой публикацией, а не только «Используется».

.PARAMETER NoFiles
    Только манифест, без файлов и без разборки.

.PARAMETER SkipDump
    Не разбирать EPF/ERF в исходники.

.PARAMETER KeepBinaries
    Скопировать бинарные EPF/ERF в <TargetDir>\bin (обычно *.epf в .gitignore,
    поэтому по умолчанию выключено).

.PARAMETER Prune
    Удалить из TargetDir подкаталоги обработок, которых нет в текущем манифесте.

.PARAMETER TimeoutSec
    Сколько ждать завершения сеанса 1С. По умолчанию 600.

.PARAMETER KeepTemp
    Не удалять временный каталог выгрузки.

.EXAMPLE
    .\epf-bsp-export.ps1 -ProjectDir C:\proj\aliev

.EXAMPLE
    .\epf-bsp-export.ps1 -ProjectDir C:\proj\aliev -Database aliev -Prune
#>

[CmdletBinding(PositionalBinding=$false)]
param(
    [Parameter(Mandatory=$false)]
    [string]$ProjectDir = (Get-Location).Path,

    [Parameter(Mandatory=$false)]
    [string]$Database,

    [Parameter(Mandatory=$false)]
    [string]$TargetDir,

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

    [Parameter(Mandatory=$false)]
    [string]$EpfPath,

    [Parameter(Mandatory=$false)]
    [switch]$Rebuild,

    [Parameter(Mandatory=$false)]
    [switch]$AllPublications,

    [Parameter(Mandatory=$false)]
    [switch]$NoFiles,

    [Parameter(Mandatory=$false)]
    [switch]$SkipDump,

    [Parameter(Mandatory=$false)]
    [switch]$KeepBinaries,

    [Parameter(Mandatory=$false)]
    [switch]$Prune,

    [Parameter(Mandatory=$false)]
    [int]$TimeoutSec = 600,

    [Parameter(Mandatory=$false)]
    [switch]$KeepTemp
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Верхнеуровневый trap: необработанная ошибка в try/finally без catch может завершить
# скрипт с кодом 0 — ложный успех без запуска платформы. Любая такая ошибка — код 1.
# py-порт: необработанное исключение и так даёт код 1.
trap { Write-Host "Error: $($_.Exception.Message) ($($_.InvocationInfo.ScriptName):$($_.InvocationInfo.ScriptLineNumber))" -ForegroundColor Red; exit 1 }

$script:SkillDir = Split-Path -Parent $PSScriptRoot
$script:SourceXml = Join-Path $script:SkillDir 'src\ВыгрузкаДополнительныхОбработок.xml'

function Write-Step([string]$Text) { Write-Host "`n== $Text" -ForegroundColor Cyan }
function Fail([string]$Text, [int]$Code = 1) { Write-Host "Ошибка: $Text" -ForegroundColor Red; exit $Code }

# Исполняемый файл текущего хоста PowerShell для дочерних вызовов скриптов навыков:
# на PS 5.1 это powershell.exe, на pwsh 7 — pwsh. Скрипты навыков работают на обоих.
function Get-PowerShellExe {
    $exeName = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh' } else { 'powershell' }
    $onWindows = ($null -eq $IsWindows) -or $IsWindows
    if ($onWindows) { $exeName += '.exe' }
    $candidate = Join-Path $PSHOME $exeName
    if (Test-Path $candidate) { return $candidate }
    return $exeName
}

# Скрипт соседнего навыка: навыки набора устанавливаются вместе в один каталог,
# поэтому epf-build/epf-dump лежат на два уровня выше scripts/ текущего навыка.
function Find-SiblingScript([string]$SkillName, [string]$ScriptName) {
    $skillsRoot = Split-Path -Parent $script:SkillDir
    $candidate = Join-Path $skillsRoot "$SkillName\scripts\$ScriptName"
    if (Test-Path $candidate) { return $candidate }
    return $null
}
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


# ---------------------------------------------------------------------------
# Проект и база
# ---------------------------------------------------------------------------
$ProjectDir = (Resolve-Path $ProjectDir).Path
$projectFile = Join-Path $ProjectDir '.v8-project.json'
$project = $null
if (Test-Path $projectFile) { $project = Get-Content $projectFile -Raw -Encoding UTF8 | ConvertFrom-Json }

if (-not $InfoBasePath -and -not ($InfoBaseServer -and $InfoBaseRef)) {
    if (-not $project) { Fail "нет .v8-project.json в $ProjectDir и не заданы параметры подключения" }
    $wanted = if ($Database) { $Database } else { [string]$project.default }
    $db = $null
    foreach ($candidate in @($project.databases)) {
        $names = @($candidate.id, $candidate.name) + @($candidate.aliases)
        if ($names -contains $wanted) { $db = $candidate; break }
    }
    if (-not $db -and -not $Database -and @($project.databases).Count -gt 0) { $db = @($project.databases)[0] }
    if (-not $db) { Fail "база '$wanted' не найдена в $projectFile" }
    if ($db.type -eq 'file' -or $db.path) { $InfoBasePath = [string]$db.path }
    else { $InfoBaseServer = [string]$db.server; $InfoBaseRef = [string]$db.ref }
    if (-not $UserName -and $db.user)     { $UserName = [string]$db.user }
    if (-not $Password -and $db.password) { $Password = [string]$db.password }
    $localFile = Join-Path $ProjectDir '.v8-project.local.json'
    if (Test-Path $localFile) {
        try {
            $local = Get-Content $localFile -Raw -Encoding UTF8 | ConvertFrom-Json
            $entry = $null
            if ($local.databases -is [System.Array]) { $entry = @($local.databases) | Where-Object { $_.id -eq $db.id } | Select-Object -First 1 }
            elseif ($local.databases) { $entry = $local.databases.PSObject.Properties[$db.id].Value }
            if ($entry) {
                if ($entry.user)     { $UserName = [string]$entry.user }
                if ($entry.password) { $Password = [string]$entry.password }
            }
        } catch { Write-Warning "не удалось прочитать $localFile : $_" }
    }
}

# Секреты: ссылки secret:// разрешены только в пароле; имя пользователя — литерал.
try {
    Assert-NoSecretReference '-UserName' $UserName
    $Password = Resolve-SecretValue $Password
} catch {
    Write-Host "Ошибка: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}

if (-not $TargetDir) {
    $processingDir = if ($project -and $project.processing) { [string]$project.processing } else { 'processing' }
    $TargetDir = Join-Path $ProjectDir (Join-Path $processingDir 'addins')
}

# ---------------------------------------------------------------------------
# Платформа
# ---------------------------------------------------------------------------
if (-not $V8Path -and $project -and $project.v8path) { $V8Path = [string]$project.v8path }
if (-not $V8Path) {
    $found = Get-ChildItem @("C:\Program Files\1cv8\*\bin\1cv8.exe", "C:\Program Files (x86)\1cv8\*\bin\1cv8.exe") -ErrorAction SilentlyContinue |
        Sort-Object { try { [version]$_.Directory.Parent.Name } catch { [version]'0.0' } } -Descending | Select-Object -First 1
    if (-not $found) { Fail "платформа 1С не найдена, укажите -V8Path" }
    $V8Path = $found.FullName
}
if (Test-Path $V8Path -PathType Container) { $V8Path = Join-Path $V8Path '1cv8.exe' }
if (-not (Test-Path $V8Path)) { Fail "не найден $V8Path" }

# ---------------------------------------------------------------------------
# Соседние навыки (epf-build, epf-dump)
# ---------------------------------------------------------------------------
$buildScript = Find-SiblingScript 'epf-build' 'epf-build.ps1'
$dumpScript  = Find-SiblingScript 'epf-dump' 'epf-dump.ps1'
$psExe = Get-PowerShellExe

$baseLabel = if ($InfoBasePath) { $InfoBasePath } else { "$InfoBaseServer/$InfoBaseRef" }
Write-Host "Проект:    $ProjectDir"
Write-Host "База:      $baseLabel (пользователь: $(if ($UserName) { $UserName } else { '<не задан>' }))"
Write-Host "Платформа: $V8Path"
Write-Host "Результат: $TargetDir"

# ---------------------------------------------------------------------------
# 1. Сборка экспортёра (во временный каталог, при устаревании)
# ---------------------------------------------------------------------------
$platformVersion = 'unknown'
try { $platformVersion = [string](Get-Item $V8Path).VersionInfo.FileVersion } catch {}
if (-not $platformVersion) { $platformVersion = 'unknown' }
$buildRoot = Join-Path ([IO.Path]::GetTempPath() + 'cc1c-epf-bsp') ("export-" + $platformVersion)
if (-not $EpfPath) { $EpfPath = Join-Path $buildRoot 'ВыгрузкаДополнительныхОбработок.epf' }

$srcNewest = [DateTime]::MinValue
if (Test-Path $script:SourceXml) {
    $srcDir = Split-Path -Parent $script:SourceXml
    foreach ($f in Get-ChildItem $srcDir -Recurse -File) {
        if ($f.LastWriteTime -gt $srcNewest) { $srcNewest = $f.LastWriteTime }
    }
}
$stale = $true
if ((Test-Path $EpfPath) -and (Test-Path $script:SourceXml)) {
    $stale = (Get-Item $EpfPath).LastWriteTime -lt $srcNewest
}

if ($Rebuild -or -not (Test-Path $EpfPath) -or $stale) {
    Write-Step "Сборка экспортёра"
    if (-not (Test-Path $script:SourceXml)) { Fail "нет исходников экспортёра: $($script:SourceXml)" }
    if (-not $buildScript) { Fail "не найден навык epf-build рядом с набором навыков — установите полный набор или укажите готовый -EpfPath" }
    New-Item -ItemType Directory -Force (Split-Path $EpfPath -Parent) | Out-Null
    # Экспортёр не содержит типизированных ссылок на метаданные, поэтому собирается без
    # подключения к целевой базе — на временной базе-заглушке, которую создаёт epf-build.
    & $psExe -NoProfile -File $buildScript -V8Path $V8Path -SourceFile $script:SourceXml -OutputFile $EpfPath
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $EpfPath)) { Fail "сборка экспортёра не удалась" }
} else {
    Write-Host "`nЭкспортёр: $EpfPath"
}

# ---------------------------------------------------------------------------
# 2. Запуск 1С в пакетном режиме
# ---------------------------------------------------------------------------
Write-Step "Выгрузка из базы"
$TempDir = Join-Path ([IO.Path]::GetTempPath() + 'cc1c-epf-bsp') ("run-" + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Force $TempDir | Out-Null

$cParam = "OUT=$TempDir"
if ($AllPublications) { $cParam += ";ONLY_USED=0" }
if ($NoFiles)         { $cParam += ";FILES=0" }

# Аргументы одной строкой: массив через ShellExecute ломает кириллицу.
$v8args = "ENTERPRISE"
if ($InfoBasePath) { $v8args += " /F `"$InfoBasePath`"" } else { $v8args += " /S `"$InfoBaseServer/$InfoBaseRef`"" }
if ($UserName) { $v8args += " /N`"$UserName`"" }
if ($Password) { $v8args += " /P`"$Password`"" }
$v8args += " /Execute `"$EpfPath`" /C `"$cParam`""
# /DisableUnsafeActionProtection обязателен: иначе открытие внешней обработки показывает модальное
# предупреждение защиты от опасных действий, и пакетный запуск зависает.
$v8args += " /DisableStartupDialogs /DisableStartupMessages /DisableUnsafeActionProtection"

$displayArgs = $v8args
if ($Password) { $displayArgs = $displayArgs -replace [regex]::Escape($Password), '***' }
Write-Host "1cv8.exe $displayArgs"
$proc = Start-Process -FilePath $V8Path -ArgumentList $v8args -PassThru
if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
    try { $proc.Kill() } catch {}
    Fail "1С не завершилась за $TimeoutSec с. Проверьте, не ждёт ли сеанс диалога (лицензия, обновление, пароль)."
}

$manifestTmp = Join-Path $TempDir 'manifest.json'
$errorTmp    = Join-Path $TempDir 'export-error.txt'
if (Test-Path $errorTmp) {
    Write-Host (Get-Content $errorTmp -Raw -Encoding UTF8) -ForegroundColor Red
    Fail "экспортёр сообщил об ошибке (см. выше)"
}
if (-not (Test-Path $manifestTmp)) {
    Fail "manifest.json не создан. Сеанс завершился без выгрузки: проверьте параметры подключения и права пользователя."
}

$manifest = Get-Content $manifestTmp -Raw -Encoding UTF8 | ConvertFrom-Json
Write-Host "Конфигурация $($manifest.Конфигурация) $($manifest.ВерсияКонфигурации), элементов: $($manifest.Количество)"

# ---------------------------------------------------------------------------
# 3. Манифест и протокол в целевой каталог
# ---------------------------------------------------------------------------
Write-Step "Сохранение в $TargetDir"
New-Item -ItemType Directory -Force $TargetDir | Out-Null
Copy-Item $manifestTmp (Join-Path $TargetDir 'manifest.json') -Force
$logTmp = Join-Path $TempDir 'export.log'
if (Test-Path $logTmp) { Copy-Item $logTmp (Join-Path $TargetDir 'export.log') -Force }

$binaries = @(Get-ChildItem $TempDir -File | Where-Object { $_.Extension -in '.epf', '.erf' })
if ($KeepBinaries -and $binaries.Count -gt 0) {
    $binDir = Join-Path $TargetDir 'bin'
    New-Item -ItemType Directory -Force $binDir | Out-Null
    $binaries | ForEach-Object { Copy-Item $_.FullName (Join-Path $binDir $_.Name) -Force }
    Write-Host "Бинарники скопированы в $binDir"
}

# ---------------------------------------------------------------------------
# 4. Разборка в исходники
# ---------------------------------------------------------------------------
$connArgs = @('-V8Path', $V8Path)
if ($InfoBasePath) { $connArgs += @('-InfoBasePath', $InfoBasePath) }
else               { $connArgs += @('-InfoBaseServer', $InfoBaseServer, '-InfoBaseRef', $InfoBaseRef) }
if ($UserName) { $connArgs += @('-UserName', $UserName) }
if ($Password) { $connArgs += @('-Password', $Password) }

$dumpFailed = @()
$dumpedDirs = @()
if (-not $SkipDump -and -not $NoFiles) {
    Write-Step "Разборка EPF/ERF в исходники"
    if (-not $dumpScript) { Fail "не найден навык epf-dump рядом с набором навыков — установите полный набор или запустите с -SkipDump" }
    foreach ($bin in $binaries) {
        $name   = [System.IO.Path]::GetFileNameWithoutExtension($bin.Name)
        $outDir = Join-Path $TargetDir $name
        $dumpedDirs += $name
        Write-Host "-- $($bin.Name)"
        if (Test-Path $outDir) { Remove-Item -LiteralPath $outDir -Recurse -Force }
        & $psExe -NoProfile -File $dumpScript @connArgs -InputFile $bin.FullName -OutputDir $outDir 2>&1 |
            ForEach-Object {
                $line = [string]$_
                if ($Password) { $line = $line -replace [regex]::Escape($Password), '***' }
                $line
            } | Select-Object -Last 4
        if ($LASTEXITCODE -ne 0) {
            $dumpFailed += $bin.Name
            Write-Host "   не разобран" -ForegroundColor Yellow
        }
    }
}

# ---------------------------------------------------------------------------
# 5. Устаревшие подкаталоги и git status
# ---------------------------------------------------------------------------
if (-not $SkipDump -and -not $NoFiles) {
    $staleDirs = Get-ChildItem $TargetDir -Directory | Where-Object { $_.Name -ne 'bin' -and $dumpedDirs -notcontains $_.Name }
    foreach ($dir in $staleDirs) {
        if ($Prune) {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force
            Write-Host "Удалён устаревший каталог: $($dir.Name)" -ForegroundColor Yellow
        } else {
            Write-Host "Устаревший каталог (нет в манифесте, удалите или запустите с -Prune): $($dir.Name)" -ForegroundColor Yellow
        }
    }
}

if (-not $KeepTemp) { Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue }
else { Write-Host "Временный каталог сохранён: $TempDir" }

$targetFull = (Resolve-Path $TargetDir).Path
if ((Get-Command git -ErrorAction SilentlyContinue) -and $targetFull.StartsWith($ProjectDir, [System.StringComparison]::OrdinalIgnoreCase)) {
    Write-Step "git status"
    Push-Location $ProjectDir
    try {
        $gitOut = & git status --short -- $targetFull 2>&1
        if ($LASTEXITCODE -eq 0) {
            if ($gitOut) { $gitOut | ForEach-Object { Write-Host $_ } } else { Write-Host "изменений нет" }
        }
    } finally { Pop-Location }
}

if ($dumpFailed.Count -gt 0) {
    Write-Host "`nНе разобраны в исходники ($($dumpFailed.Count)): $($dumpFailed -join ', ')" -ForegroundColor Yellow
    Write-Host "Разборка требует монопольного доступа конфигуратора к базе. Закройте конфигуратор и повторите с -SkipDump:`$false, либо запустите с -KeepBinaries и разберите позже." -ForegroundColor Yellow
    exit 2
}

Write-Host "`nГотово." -ForegroundColor Green
exit 0
