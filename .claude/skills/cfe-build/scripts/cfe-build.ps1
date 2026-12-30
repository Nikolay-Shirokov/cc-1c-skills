# cfe-build v1.0 — Build 1C extension .cfe for a specific platform version
<#
.SYNOPSIS
    Сборка расширения 1С в .cfe под конкретную версию платформы

.DESCRIPTION
    Собирает .cfe платформой, отличной от основной (например, прод на 8.5.1,
    а разработка на 8.5.4). Формат XML-выгрузки привязан к версии платформы
    (8.5.1 -> 2.21, 8.5.4 -> 2.22); младшая платформа не читает файлы старшей,
    поэтому исходники при необходимости даунгрейдятся в рабочую копию.

    Пайплайн:
      1. Файловая ИБ (создаётся при отсутствии) + загрузка .cf основной конфы
      2. Копия исходников расширения с пониженным version="X.Y" (если надо)
      3. /LoadConfigFromFiles -Extension
      4. /UpdateDBCfg
      5. /DumpCfg -Extension -> .cfe

    Рабочая база сохраняется между запусками — повторные сборки быстрые
    (шаги 3-5 без перезаливки .cf).

.PARAMETER ExtensionDir
    Каталог XML-исходников расширения (с Configuration.xml)

.PARAMETER PlatformVersion
    Целевая версия платформы: "8.5.1" или "8.5.1.1529" (берётся из
    C:\Program Files\1cv8\). Альтернатива -V8Path.

.PARAMETER V8Path
    Путь к каталогу bin платформы или 1cv8.exe (вместо -PlatformVersion)

.PARAMETER ConfigFile
    Путь к .cf основной конфигурации. Обязателен при создании новой базы;
    при повторных сборках не нужен (конфигурация уже в базе).

.PARAMETER WorkBase
    Каталог рабочей файловой ИБ. Умолчание: <тек.каталог>\tmp\ib<версия>

.PARAMETER OutputFile
    Путь к выходному .cfe. Умолчание: <тек.каталог>\<ИмяРасш>_<Версия>.cfe

.PARAMETER ExtensionName
    Имя расширения. Умолчание: <Name> из Configuration.xml

.PARAMETER FormatVersion
    Целевой формат сериализации (2.21 и т.п.). Умолчание: из карты
    platform->format либо версия исходников.

.PARAMETER ForceConfig
    Перезагрузить .cf даже если база уже существует

.EXAMPLE
    .\cfe-build.ps1 -ExtensionDir "ext_src" -PlatformVersion "8.5.1" -ConfigFile "1Cv8.cf" -OutputFile "ext_1.0.2.2.cfe"

.EXAMPLE
    .\cfe-build.ps1 -ExtensionDir "ext_src" -PlatformVersion "8.5.1" -OutputFile "ext_1.0.2.3.cfe"   # повторная сборка, база уже есть
#>

[CmdletBinding(PositionalBinding=$false)]
param(
    [Parameter(Mandatory=$true)]
    [string]$ExtensionDir,

    [Parameter(Mandatory=$false)]
    [string]$PlatformVersion,

    [Parameter(Mandatory=$false)]
    [string]$V8Path,

    [Parameter(Mandatory=$false)]
    [string]$ConfigFile,

    [Parameter(Mandatory=$false)]
    [string]$WorkBase,

    [Parameter(Mandatory=$false)]
    [string]$OutputFile,

    [Parameter(Mandatory=$false)]
    [string]$ExtensionName,

    [Parameter(Mandatory=$false)]
    [string]$FormatVersion,

    [Parameter(Mandatory=$false)]
    [switch]$ForceConfig
)

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Карта "платформа (первые 2 числа)" -> формат XML-сериализации.
# Дополнять по мере появления новых версий.
$FormatMap = @{
    "8.5.1" = "2.21"
    "8.5.4" = "2.22"
}

function Fail($msg) { Write-Host "Error: $msg" -ForegroundColor Red; exit 1 }

function Invoke-Designer([string[]]$arguments, [string]$whatFor) {
    $logFile = Join-Path $script:tempDir "$whatFor.log"
    $arguments += "/Out", "`"$logFile`""
    $arguments += "/DisableStartupDialogs"
    Write-Host "Running: 1cv8.exe $($arguments -join ' ')"
    $process = Start-Process -FilePath $script:V8Exe -ArgumentList $arguments -NoNewWindow -Wait -PassThru
    $code = $process.ExitCode
    $log = ""
    if (Test-Path $logFile) { $log = Get-Content $logFile -Raw -ErrorAction SilentlyContinue }
    if ($code -ne 0) {
        Write-Host "Error in $whatFor (exit $code)" -ForegroundColor Red
        if ($log) { Write-Host "--- Log ---"; Write-Host $log; Write-Host "--- End ---" }
        exit $code
    }
    return $log
}

# --- Resolve extension dir ---
$ExtensionDir = (Resolve-Path $ExtensionDir -ErrorAction SilentlyContinue).Path
if (-not $ExtensionDir) { Fail "ExtensionDir not found" }
$cfgXmlPath = Join-Path $ExtensionDir "Configuration.xml"
if (-not (Test-Path $cfgXmlPath)) { Fail "Configuration.xml not found in $ExtensionDir" }

# --- Read name/version/format from Configuration.xml ---
$cfgXml = Get-Content $cfgXmlPath -Raw -Encoding UTF8
if (-not $ExtensionName) {
    if ($cfgXml -match '<Name>([^<]+)</Name>') { $ExtensionName = $Matches[1] } else { Fail "Cannot read <Name> from Configuration.xml" }
}
$extVersion = ""
if ($cfgXml -match '<Version>([^<]+)</Version>') { $extVersion = $Matches[1] }
$srcFormat = ""
if ($cfgXml -match 'version="(2\.\d+)"') { $srcFormat = $Matches[1] }
Write-Host "Extension: $ExtensionName $extVersion (source format: $srcFormat)"

# --- Resolve platform ---
if (-not $V8Path) {
    if (-not $PlatformVersion) { Fail "specify -PlatformVersion or -V8Path" }
    $found = Get-ChildItem "C:\Program Files\1cv8\$PlatformVersion*\bin\1cv8.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { Fail "platform '$PlatformVersion' not found under C:\Program Files\1cv8" }
    $V8Path = $found.FullName
} elseif (Test-Path $V8Path -PathType Container) {
    $V8Path = Join-Path $V8Path "1cv8.exe"
}
if (-not (Test-Path $V8Path)) { Fail "1cv8.exe not found at $V8Path" }
$script:V8Exe = $V8Path
# Вытащить "8.5.1" из пути "...1cv8\8.5.1.1529\bin\1cv8.exe"
$platPrefix = ""
if ($V8Path -match '1cv8\\(\d+\.\d+\.\d+)\.\d+\\bin') { $platPrefix = $Matches[1] }
elseif ($V8Path -match '1cv8\\(\d+\.\d+\.\d+)\\bin') { $platPrefix = $Matches[1] }
Write-Host "Platform: $V8Path (prefix: $platPrefix)"

# --- Target format ---
if (-not $FormatVersion) {
    if ($platPrefix -and $FormatMap.ContainsKey($platPrefix)) { $FormatVersion = $FormatMap[$platPrefix] }
    else {
        $FormatVersion = $srcFormat
        Write-Host "[warn] unknown platform prefix '$platPrefix' - assuming target format = source ($srcFormat). Override with -FormatVersion." -ForegroundColor Yellow
    }
}

# --- Defaults ---
if (-not $WorkBase) {
    $suffix = ($platPrefix -replace '\.', '')
    if (-not $suffix) { $suffix = "x" }
    $WorkBase = Join-Path (Get-Location) "tmp\ib$suffix"
}
$WorkBase = [IO.Path]::GetFullPath($WorkBase)
if ($ConfigFile) { $ConfigFile = [IO.Path]::GetFullPath($ConfigFile) }
if (-not $OutputFile) { $OutputFile = Join-Path (Get-Location) "${ExtensionName}_${extVersion}.cfe" }
$OutputFile = [IO.Path]::GetFullPath($OutputFile)
$outDir = Split-Path $OutputFile -Parent
if ($outDir -and -not (Test-Path $outDir)) { New-Item -ItemType Directory -Path $outDir -Force | Out-Null }

$script:tempDir = Join-Path ([IO.Path]::GetTempPath()) "cfe_build_$(Get-Random)"
New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

try {
    # --- Work base ---
    $baseExists = Test-Path (Join-Path $WorkBase "1Cv8.1CD")
    if (-not $baseExists) {
        Write-Host "Creating file infobase: $WorkBase"
        & $V8Path CREATEINFOBASE "File=`"$WorkBase`"" | Out-Null
        if (-not (Test-Path (Join-Path $WorkBase "1Cv8.1CD"))) { Fail "infobase was not created in $WorkBase" }
    }

    if ($ConfigFile -and ((-not $baseExists) -or $ForceConfig)) {
        Write-Host "Loading main configuration: $ConfigFile"
        Invoke-Designer @("DESIGNER", "/F", "`"$WorkBase`"", "/LoadCfg", "`"$ConfigFile`"") "load_cfg" | Out-Null
    } elseif ((-not $baseExists) -and (-not $ConfigFile)) {
        Fail "new work base needs -ConfigFile (main config .cf) for borrowed objects"
    } else {
        Write-Host "Work base: $WorkBase (config already loaded, use -ForceConfig to reload)"
    }

    # --- Prepare sources (downgrade format if needed) ---
    $srcDir = $ExtensionDir
    if ($srcFormat -and $FormatVersion -and ($srcFormat -ne $FormatVersion)) {
        $srcDir = Join-Path $WorkBase "_extsrc"
        if (Test-Path $srcDir) { Remove-Item $srcDir -Recurse -Force }
        Copy-Item $ExtensionDir $srcDir -Recurse
        Get-ChildItem $srcDir -Recurse -Filter *.xml | ForEach-Object {
            (Get-Content $_.FullName -Raw -Encoding UTF8) -replace [regex]::Escape("version=`"$srcFormat`""), "version=`"$FormatVersion`"" |
                Set-Content $_.FullName -Encoding UTF8 -NoNewline
        }
        Write-Host "Sources copied to $srcDir with format downgraded $srcFormat -> $FormatVersion"
    } else {
        Write-Host "Source format $srcFormat matches target - loading as-is"
    }

    # --- Load extension ---
    Write-Host "Loading extension '$ExtensionName'..."
    $loadLog = Invoke-Designer @("DESIGNER", "/F", "`"$WorkBase`"", "/LoadConfigFromFiles", "`"$srcDir`"", "-Format", "Hierarchical", "-Extension", "`"$ExtensionName`"") "load_ext"
    $dropped = ([regex]::Matches($loadLog, 'Неверное свойство')).Count
    if ($dropped -gt 0) {
        Write-Host "[info] $dropped propert(ies) unknown to this platform were dropped (expected when downgrading) - safe" -ForegroundColor Yellow
    }

    # --- Update DB ---
    Write-Host "Updating database configuration..."
    Invoke-Designer @("DESIGNER", "/F", "`"$WorkBase`"", "/UpdateDBCfg") "update_db" | Out-Null

    # --- Dump .cfe ---
    Write-Host "Dumping .cfe..."
    Invoke-Designer @("DESIGNER", "/F", "`"$WorkBase`"", "/DumpCfg", "`"$OutputFile`"", "-Extension", "`"$ExtensionName`"") "dump_cfe" | Out-Null

    if (Test-Path $OutputFile) {
        $size = (Get-Item $OutputFile).Length
        Write-Host "`nDone: $OutputFile ($size bytes)" -ForegroundColor Green
        Write-Host "Built with: $V8Path"
    } else { Fail "output file was not created" }

} finally {
    if (Test-Path $tempDir) { Remove-Item $tempDir -Recurse -Force -ErrorAction SilentlyContinue }
}
