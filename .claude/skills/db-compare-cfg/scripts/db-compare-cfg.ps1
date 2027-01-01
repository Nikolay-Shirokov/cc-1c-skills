# db-compare-cfg v1.0 — Designer /CompareCfg
[CmdletBinding(PositionalBinding=$false)]
param(
    [string]$V8Path,
    [string]$InfoBasePath,
    [string]$InfoBaseServer,
    [string]$InfoBaseRef,
    [string]$UserName,
    [string]$Password,
    [string]$RepositoryPath,
    [string]$RepositoryUser,
    [string]$RepositoryPassword,
    [string]$Extension,
    [ValidateSet('MainConfiguration','DBConfiguration','VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration','ConfigurationRepository','ExtensionConfigurationRepository','File')]
    [string]$FirstConfigurationType,
    [string]$FirstName,
    [string]$FirstFile,
    [string]$FirstVersion,
    [ValidateSet('MainConfiguration','DBConfiguration','VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration','ConfigurationRepository','ExtensionConfigurationRepository','File')]
    [string]$SecondConfigurationType,
    [string]$SecondName,
    [string]$SecondFile,
    [string]$SecondVersion,
    [ValidateSet('ByObjectNames','ByObjectIDs')]
    [string]$MappingRule,
    [string]$Objects,
    [ValidateSet('Brief','Full')]
    [string]$ReportType = 'Full',
    [ValidateSet('txt','mxl')]
    [string]$ReportFormat = 'txt',
    [string]$ReportFile,
    [ValidateSet('Summary','Objects','Full')]
    [string]$Mode = 'Summary',
    [switch]$IncludeChangedObjects,
    [switch]$IncludeDeletedObjects,
    [switch]$IncludeAddedObjects,
    [string[]]$AdditionalV8Arguments = @()
)

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'

function Fail([string]$Message) { throw $Message }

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
$script:SecretProviderRegex = '^[A-Za-z0-9][A-Za-z0-9._-]*function Clean-Path([string]$Value, [string]$Label) {
    if (-not $Value) { return $Value }
    $v = $Value.Trim()
    if ($v.Length -ge 2 -and $v[0] -eq $v[$v.Length - 1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
        $v = $v.Substring(1, $v.Length - 2).Trim()
    }
    if ($v -match '^[A-Za-z]:(?![\\/])') { Fail ($Label + ' must be an absolute path, not drive-relative') }
    if ($v.Contains('"')) { Fail ($Label + ' contains a quote character') }
    return $v
}

function Work-Path([string]$Path, [string]$Base) {
    if (-not $Path) { return $Path }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|[\\/]{2})') {
        $Path = [System.IO.Path]::GetFullPath((Join-Path $Base $Path))
    } else {
        $Path = [System.IO.Path]::GetFullPath($Path)
    }
    while ($Path.Length -gt 3 -and ($Path[$Path.Length - 1] -eq '\' -or $Path[$Path.Length - 1] -eq '/')) {
        $Path = $Path.Substring(0, $Path.Length - 1)
    }
    return $Path
}

function Find-ProjectFile {
    $dir = (Get-Location).ProviderPath
    for ($i = 0; $i -lt 30 -and $dir; $i++) {
        $candidate = Join-Path $dir '.v8-project.json'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        $parent = [System.IO.Directory]::GetParent($dir)
        if (-not $parent) { break }
        $dir = $parent.FullName
    }
    return $null
}

function Read-Project {
    $file = Find-ProjectFile
    if (-not $file) { return $null }
    try { return (Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json) }
    catch { Fail ('cannot parse ' + $file + ': ' + $_.Exception.Message) }
}

function Same-Path([string]$A, [string]$B) {
    if (-not $A -or -not $B) { return $false }
    try {
        return ([System.IO.Path]::GetFullPath($A).TrimEnd('\','/')).Equals(
            [System.IO.Path]::GetFullPath($B).TrimEnd('\','/'),
            [System.StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}

function Find-ProjectDatabase($Project, [string]$ProjectFile) {
    if (-not $Project -or -not $Project.databases -or -not $ProjectFile) { return $null }
    foreach ($db in $Project.databases) {
        if ($InfoBasePath -and $db.path) {
            $candidate = Join-Path (Split-Path $ProjectFile -Parent) ([string]$db.path)
            if (Same-Path $candidate $InfoBasePath) { return $db }
        }
        if ($InfoBaseServer -and $InfoBaseRef -and $db.server -and $db.ref) {
            if ($db.server.Equals($InfoBaseServer, [StringComparison]::OrdinalIgnoreCase) -and
                $db.ref.Equals($InfoBaseRef, [StringComparison]::OrdinalIgnoreCase)) { return $db }
        }
    }
    return $null
}

function Resolve-Password([string]$Value) {
    return (Resolve-SecretValue $Value)
}


function Resolve-RepositorySettings($Database, [bool]$NeedsRepository, [bool]$NeedsExtensionRepository) {
    $record = $null
    if ($Extension) {
        if ($Database -and $Database.extensions) {
            foreach ($item in $Database.extensions) {
                if ($item.name -and $item.name.Equals($Extension, [StringComparison]::OrdinalIgnoreCase)) {
                    $record = $item.repository
                    break
                }
            }
        }
        if ($NeedsExtensionRepository -and -not $record) {
            Fail ('repository settings for extension ' + $Extension + ' not found in .v8-project.json')
        }
    } elseif ($Database) {
        $record = $Database.repository
    }
    $path = if ($RepositoryPath) { $RepositoryPath } elseif ($record -and $record.path) { [string]$record.path } else { '' }
    $user = if ($RepositoryUser) { $RepositoryUser } elseif ($record -and $record.user) { [string]$record.user } else { '' }
    $password = if ($RepositoryPassword) { $RepositoryPassword } elseif ($record -and $record.password) { [string]$record.password } else { '' }
    if ($NeedsExtensionRepository -and -not $Extension) {
        Fail '-Extension is required when comparing ExtensionConfigurationRepository'
    }
    if ($NeedsRepository -and -not $path) {
        Fail 'repository comparison requires -RepositoryPath or a repository.path entry in .v8-project.json'
    }
    if ($user -like 'secret://*') {
        Fail '-RepositoryUser must be a literal login; secret references are supported only for passwords'
    }
    return [pscustomobject]@{ Path = $path; User = $user; Password = (Resolve-Password $password) }
}

function Resolve-V8Path([string]$Explicit, $Project, $Database) {
    $path = $Explicit
    if (-not $path) {
        if ($Database -and $Database.v8path) { $path = [string]$Database.v8path }
        elseif ($Project -and $Project.v8path) { $path = [string]$Project.v8path }
    }
    if (-not $path) {
        $candidates = @(
            Get-ChildItem 'C:\Program Files\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
            Get-ChildItem 'C:\Program Files (x86)\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
        ) | Sort-Object { try { [version]$_.Directory.Parent.Name } catch { [version]'0.0' } } -Descending
        if ($candidates.Count -gt 0) {
            $path = $candidates[0].FullName
            Write-Host ('Auto-selected platform: ' + $path)
        } else { Fail '1C executable not found. Specify -V8Path' }
    }
    if (Test-Path -LiteralPath $path -PathType Container) { $path = Join-Path $path '1cv8.exe' }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Fail ('1C executable not found at ' + $path) }
    if ((Split-Path $path -Leaf) -match '^ibcmd') {
        Fail 'db-compare-cfg requires 1cv8.exe (Designer); ibcmd does not support /CompareCfg'
    }
    return $path
}

function Secure-Enabled($Project, $Database) {
    if ($Database -and $Database.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Database.secureCommandLine -is [bool]) { return $Database.secureCommandLine }
        Fail 'secureCommandLine in databases[] must be a JSON boolean (true/false)'
    }
    if ($Project -and $Project.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Project.secureCommandLine -is [bool]) { return $Project.secureCommandLine }
        Fail 'secureCommandLine in .v8-project.json must be a JSON boolean (true/false)'
    }
    return $false
}

function Quote-IfNeeded([string]$Value) {
    if ($Value -match '[\s"]' -and -not $Value.Contains('"')) { return '"' + $Value + '"' }
    return $Value
}
function Quote-Text([string]$Value) { return '"' + $Value.Replace('"','""') + '"' }

function Mask-Arguments([string[]]$Arguments) {
    $out = @()
    $hideNext = $false
    foreach ($token in $Arguments) {
        if ($hideNext) { $out += '***'; $hideNext = $false }
        elseif ($token -ieq '/P' -or $token -ieq '/N') { $out += $token; $hideNext = $true }
        elseif ($token.StartsWith('/ConfigurationRepositoryP', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryP***' }
        elseif ($token.StartsWith('/ConfigurationRepositoryN', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryN***' }
        elseif ($token.StartsWith('/P', [StringComparison]::OrdinalIgnoreCase) -or
                $token.StartsWith('/N', [StringComparison]::OrdinalIgnoreCase)) { $out += ($token.Substring(0,2) + '***') }
        else { $out += $token }
    }
    return $out
}

function Build-Launch([string[]]$Arguments, [bool]$Secure) {
    $display = (Mask-Arguments $Arguments) -join ' '
    if (-not $Secure) { return [pscustomobject]@{ Arguments = $Arguments; Display = $display; CommandFile = $null; Projection = $null } }
    $line = $Arguments -join ' '
    if ($line.IndexOf([char]10) -ge 0 -or $line.IndexOf([char]13) -ge 0 -or $line.IndexOf([char]0) -ge 0) {
        Fail 'the platform command contains a line break or NUL; a /@ file is one line'
    }
    $dir = Join-Path ([IO.Path]::GetTempPath()) ('1c-secure-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    try {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            [System.Security.Principal.WindowsIdentity]::GetCurrent().User,
            'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
        Set-Acl -Path $dir -AclObject $acl
        $codePage = [System.Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage
        if ($codePage -eq 65001) {
            $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        } else {
            $encoding = [System.Text.Encoding]::GetEncoding(
                $codePage, [System.Text.EncoderFallback]::ExceptionFallback,
                [System.Text.DecoderFallback]::ExceptionFallback)
        }
        $commandFile = Join-Path $dir 'command.txt'
        [System.IO.File]::WriteAllText($commandFile, $line, $encoding)
        if ([System.IO.File]::ReadAllText($commandFile, $encoding) -ne $line) { throw 'read-back differs from command' }
    } catch {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
        Fail ('cannot prepare secure /@ file: ' + $_.Exception.Message)
    }
    $commandFile = Join-Path $dir 'command.txt'
    return [pscustomobject]@{ Arguments = @('/@"' + $commandFile + '"'); Display = '/@"' + $commandFile + '"'; CommandFile = $commandFile; Projection = $display }
}

function Remove-Launch($Plan) {
    if ($Plan -and $Plan.CommandFile) {
        Remove-Item -LiteralPath (Split-Path $Plan.CommandFile -Parent) -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Decode-PlatformBytes([byte[]]$Bytes) {
    if (-not $Bytes -or $Bytes.Length -eq 0) { return '' }
    try {
        $strict = New-Object System.Text.UTF8Encoding($false, $true)
        return $strict.GetString($Bytes)
    } catch { return [System.Text.Encoding]::GetEncoding(866).GetString($Bytes) }
}

function Invoke-Platform([string]$Exe, [string[]]$Arguments, [string]$TempDir) {
    $stdoutFile = Join-Path $TempDir 'stdout.bin'
    $stderrFile = Join-Path $TempDir 'stderr.bin'
    $proc = Start-Process -FilePath $Exe -ArgumentList ($Arguments -join ' ') -Wait -PassThru -NoNewWindow -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile
    $stdout = if (Test-Path $stdoutFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stdoutFile)) } else { '' }
    $stderr = if (Test-Path $stderrFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stderrFile)) } else { '' }
    return [pscustomobject]@{ ExitCode = $proc.ExitCode; Output = (($stdout + [Environment]::NewLine + $stderr).Trim()) }
}

function Test-CompareSide([string]$Label, [string]$Type, [string]$Name, [string]$File, [string]$Version) {
    $nameTypes = @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')
    $versionTypes = @('ConfigurationRepository','ExtensionConfigurationRepository')
    if (-not $Type) { Fail ('specify -' + $Label + 'ConfigurationType') }
    if ($nameTypes -contains $Type -and -not $Name) { Fail ('-' + $Label + 'Name is required for ' + $Type) }
    if ($versionTypes -contains $Type -and -not $Version) { Fail ('-' + $Label + 'Version is required for ' + $Type) }
    if ($Type -eq 'File' -and -not $File) { Fail ('-' + $Label + 'File is required when configuration type is File') }
    if ($Type -ne 'File' -and $File) { Fail ('-' + $Label + 'File is only valid when configuration type is File') }
    if (($nameTypes -notcontains $Type) -and $Name) { Fail ('-' + $Label + 'Name is not used with ' + $Type) }
    if (($versionTypes -notcontains $Type) -and $Version) { Fail ('-' + $Label + 'Version is not used with ' + $Type) }
    if ($File -and -not (Test-Path -LiteralPath $File -PathType Leaf)) { Fail ('-' + $Label + 'File not found: ' + $File) }
}

$TempDir = $null
$Plan = $null
$FinalExitCode = 1
try {
    $V8Path = Clean-Path $V8Path '-V8Path'
    $InfoBasePath = Clean-Path $InfoBasePath '-InfoBasePath'
    $FirstFile = Clean-Path $FirstFile '-FirstFile'
    $SecondFile = Clean-Path $SecondFile '-SecondFile'
    $Objects = Clean-Path $Objects '-Objects'
    $ReportFile = Clean-Path $ReportFile '-ReportFile'
    $RepositoryPath = Clean-Path $RepositoryPath '-RepositoryPath'

    $ProjectFile = Find-ProjectFile
    $ProjectRoot = (Get-Location).ProviderPath
    if ($ProjectFile) { $ProjectRoot = Split-Path $ProjectFile -Parent }
    if ($InfoBasePath) { $InfoBasePath = Work-Path $InfoBasePath $ProjectRoot }
    foreach ($pathName in @('FirstFile','SecondFile','Objects','ReportFile')) {
        $value = Get-Variable -Name $pathName -ValueOnly
        if ($value) { Set-Variable -Name $pathName -Value (Work-Path $value (Get-Location).ProviderPath) }
    }

    if ($InfoBasePath -and ($InfoBaseServer -or $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if (([bool]$InfoBaseServer) -ne ([bool]$InfoBaseRef)) { Fail 'specify both -InfoBaseServer and -InfoBaseRef' }
    if (-not $InfoBasePath -and -not ($InfoBaseServer -and $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if ($InfoBasePath -and -not (Test-Path -LiteralPath (Join-Path $InfoBasePath '1Cv8.1CD') -PathType Leaf)) {
        Fail ('information base not found at ' + $InfoBasePath + ' (no 1Cv8.1CD)')
    }
    if ($Objects -and -not (Test-Path -LiteralPath $Objects -PathType Leaf)) { Fail ('-Objects not found: ' + $Objects) }
    Test-CompareSide 'First' $FirstConfigurationType $FirstName $FirstFile $FirstVersion
    Test-CompareSide 'Second' $SecondConfigurationType $SecondName $SecondFile $SecondVersion
    foreach ($token in $AdditionalV8Arguments) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs)') {
            Fail ('AdditionalV8Arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }

    $Project = Read-Project
    $Database = Find-ProjectDatabase $Project $ProjectFile
    if ($Database) {
        if (-not $UserName -and $Database.user) { $UserName = [string]$Database.user }
        if (-not $Password -and $Database.password) { $Password = [string]$Database.password }
    }
    if ($UserName -like 'secret://*') { Fail '-UserName must be a literal login; secret references are supported only for -Password' }
    $Password = Resolve-Password $Password
    $NeedsExtensionRepository = ($FirstConfigurationType -eq 'ExtensionConfigurationRepository' -or $SecondConfigurationType -eq 'ExtensionConfigurationRepository')
    $NeedsRepository = ($NeedsExtensionRepository -or $FirstConfigurationType -eq 'ConfigurationRepository' -or $SecondConfigurationType -eq 'ConfigurationRepository')
    $Repository = Resolve-RepositorySettings $Database $NeedsRepository $NeedsExtensionRepository
    $V8Path = Resolve-V8Path $V8Path $Project $Database
    $Secure = Secure-Enabled $Project $Database

    if (-not $ReportFile) {
        $extension = if ($ReportFormat -eq 'mxl') { '.mxl' } else { '.txt' }
        $ReportFile = Join-Path ([IO.Path]::GetTempPath()) ('1c_compare_cfg_' + [guid]::NewGuid().ToString('N') + $extension)
    } else {
        $parent = Split-Path $ReportFile -Parent
        if ($parent -and -not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    }
    foreach ($inputPath in @($FirstFile,$SecondFile,$Objects)) {
        if ($inputPath -and (Same-Path $ReportFile $inputPath)) {
            Fail '-ReportFile must not overwrite -FirstFile, -SecondFile, or -Objects'
        }
    }
    if (Test-Path -LiteralPath $ReportFile -PathType Leaf) {
        Remove-Item -LiteralPath $ReportFile -Force
    }

    $arguments = @('DESIGNER')
    if ($InfoBasePath) { $arguments += '/F', (Quote-IfNeeded $InfoBasePath) }
    else { $arguments += '/S', (Quote-Text ($InfoBaseServer + '/' + $InfoBaseRef)) }
    if ($UserName) { $arguments += '/N' + (Quote-Text $UserName) }
    if ($Password) { $arguments += '/P' + (Quote-Text $Password) }
    if ($Repository.Path) {
        $arguments += '/ConfigurationRepositoryF' + (Quote-Text $Repository.Path)
        if ($Repository.User) { $arguments += '/ConfigurationRepositoryN' + (Quote-Text $Repository.User) }
        if ($Repository.Password) { $arguments += '/ConfigurationRepositoryP' + (Quote-Text $Repository.Password) }
    }
    $arguments += '/DisableStartupDialogs', '/CompareCfg'
    if ($Extension) { $arguments += '-Extension', (Quote-IfNeeded $Extension) }
    foreach ($side in @(
        @{ Label='First'; Type=$FirstConfigurationType; Name=$FirstName; File=$FirstFile; Version=$FirstVersion },
        @{ Label='Second'; Type=$SecondConfigurationType; Name=$SecondName; File=$SecondFile; Version=$SecondVersion }
    )) {
        $arguments += ('-' + $side.Label + 'ConfigurationType'), $side.Type
        if ($side.Type -eq 'File') { $arguments += ('-' + $side.Label + 'File'), (Quote-IfNeeded $side.File) }
        elseif ($side.Type -in @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')) {
            $arguments += ('-' + $side.Label + 'Name'), (Quote-IfNeeded $side.Name)
        } elseif ($side.Type -in @('ConfigurationRepository','ExtensionConfigurationRepository')) {
            $arguments += ('-' + $side.Label + 'Version'), (Quote-IfNeeded $side.Version)
        }
    }
    if ($MappingRule) { $arguments += '-MappingRule', $MappingRule }
    if ($Objects) { $arguments += '-Objects', (Quote-IfNeeded $Objects) }
    $arguments += '-ReportType', $ReportType, '-ReportFormat', $ReportFormat, '-ReportFile', (Quote-IfNeeded $ReportFile)
    if ($IncludeChangedObjects) { $arguments += '-IncludeChangedObjects' }
    if ($IncludeDeletedObjects) { $arguments += '-IncludeDeletedObjects' }
    if ($IncludeAddedObjects) { $arguments += '-IncludeAddedObjects' }

    $ProjectArgs = @()
    if ($Database -and $Database.v8args) { $ProjectArgs = @($Database.v8args) }
    elseif ($Project -and $Project.v8args) { $ProjectArgs = @($Project.v8args) }
    foreach ($token in (@($ProjectArgs) + @($AdditionalV8Arguments))) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs|configurationrepositoryf|configurationrepositoryn|configurationrepositoryp)' -or $token -match '^-extension(?:$|=)') {
            Fail ('arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }
    $arguments += @($ProjectArgs | ForEach-Object { Quote-IfNeeded ([string]$_) })
    $arguments += @($AdditionalV8Arguments | ForEach-Object { Quote-IfNeeded $_ })

    $TempDir = Join-Path ([IO.Path]::GetTempPath()) ('db_compare_cfg_' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $TempDir -Force | Out-Null
    $LogFile = Join-Path $TempDir 'designer.log'
    $arguments += '/Out', (Quote-IfNeeded $LogFile)
    $Plan = Build-Launch $arguments $Secure
    Write-Host ('Running: 1cv8.exe ' + $Plan.Display)
    if ($Plan.CommandFile) { Write-Host ('Command: ' + $Plan.Projection) }

    $Result = Invoke-Platform $V8Path $Plan.Arguments $TempDir
    $Log = if (Test-Path -LiteralPath $LogFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($LogFile)) } else { '' }
    if ($Log) {
        Write-Host '--- Log ---'
        Write-Host $Log.TrimEnd()
        Write-Host '--- End ---'
    }
    if ($Result.Output) {
        Write-Host '--- Вывод платформы ---'
        Write-Host $Result.Output
        Write-Host '--- End ---'
    }
    if ($Result.ExitCode -ne 0) {
        Write-Host ('Error: configuration comparison failed (code: ' + $Result.ExitCode + ')') -ForegroundColor Red
        $FinalExitCode = $Result.ExitCode
    } elseif (-not (Test-Path -LiteralPath $ReportFile -PathType Leaf) -or (Get-Item -LiteralPath $ReportFile).Length -eq 0) {
        Write-Host 'Error: Designer returned exit code 0 but did not create the comparison report' -ForegroundColor Red
        $FinalExitCode = 1
    } else {
        Write-Host 'Configuration comparison completed successfully' -ForegroundColor Green
        Write-Host ('Report: ' + $ReportFile)
        Write-Host ('Format: ' + $ReportFormat + '; mode: ' + $Mode.ToLowerInvariant())
        Write-Host ('Report size: ' + (Get-Item -LiteralPath $ReportFile).Length + ' bytes')
        Write-Host 'Read the report file using the requested mode before presenting the comparison.'
        $FinalExitCode = 0
    }
} catch {
    Write-Host ('Error: ' + $_.Exception.Message) -ForegroundColor Red
    $FinalExitCode = 1
} finally {
    Remove-Launch $Plan
    if ($TempDir -and (Test-Path -LiteralPath $TempDir)) {
        Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $FinalExitCode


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
            $hint = if ($Spec.Command -match '\.(cmd|bat)function Clean-Path([string]$Value, [string]$Label) {
    if (-not $Value) { return $Value }
    $v = $Value.Trim()
    if ($v.Length -ge 2 -and $v[0] -eq $v[$v.Length - 1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
        $v = $v.Substring(1, $v.Length - 2).Trim()
    }
    if ($v -match '^[A-Za-z]:(?![\\/])') { Fail ($Label + ' must be an absolute path, not drive-relative') }
    if ($v.Contains('"')) { Fail ($Label + ' contains a quote character') }
    return $v
}

function Work-Path([string]$Path, [string]$Base) {
    if (-not $Path) { return $Path }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|[\\/]{2})') {
        $Path = [System.IO.Path]::GetFullPath((Join-Path $Base $Path))
    } else {
        $Path = [System.IO.Path]::GetFullPath($Path)
    }
    while ($Path.Length -gt 3 -and ($Path[$Path.Length - 1] -eq '\' -or $Path[$Path.Length - 1] -eq '/')) {
        $Path = $Path.Substring(0, $Path.Length - 1)
    }
    return $Path
}

function Find-ProjectFile {
    $dir = (Get-Location).ProviderPath
    for ($i = 0; $i -lt 30 -and $dir; $i++) {
        $candidate = Join-Path $dir '.v8-project.json'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        $parent = [System.IO.Directory]::GetParent($dir)
        if (-not $parent) { break }
        $dir = $parent.FullName
    }
    return $null
}

function Read-Project {
    $file = Find-ProjectFile
    if (-not $file) { return $null }
    try { return (Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json) }
    catch { Fail ('cannot parse ' + $file + ': ' + $_.Exception.Message) }
}

function Same-Path([string]$A, [string]$B) {
    if (-not $A -or -not $B) { return $false }
    try {
        return ([System.IO.Path]::GetFullPath($A).TrimEnd('\','/')).Equals(
            [System.IO.Path]::GetFullPath($B).TrimEnd('\','/'),
            [System.StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}

function Find-ProjectDatabase($Project, [string]$ProjectFile) {
    if (-not $Project -or -not $Project.databases -or -not $ProjectFile) { return $null }
    foreach ($db in $Project.databases) {
        if ($InfoBasePath -and $db.path) {
            $candidate = Join-Path (Split-Path $ProjectFile -Parent) ([string]$db.path)
            if (Same-Path $candidate $InfoBasePath) { return $db }
        }
        if ($InfoBaseServer -and $InfoBaseRef -and $db.server -and $db.ref) {
            if ($db.server.Equals($InfoBaseServer, [StringComparison]::OrdinalIgnoreCase) -and
                $db.ref.Equals($InfoBaseRef, [StringComparison]::OrdinalIgnoreCase)) { return $db }
        }
    }
    return $null
}

function Resolve-Password([string]$Value) {
    return (Resolve-SecretValue $Value)
}


function Resolve-RepositorySettings($Database, [bool]$NeedsRepository, [bool]$NeedsExtensionRepository) {
    $record = $null
    if ($Extension) {
        if ($Database -and $Database.extensions) {
            foreach ($item in $Database.extensions) {
                if ($item.name -and $item.name.Equals($Extension, [StringComparison]::OrdinalIgnoreCase)) {
                    $record = $item.repository
                    break
                }
            }
        }
        if ($NeedsExtensionRepository -and -not $record) {
            Fail ('repository settings for extension ' + $Extension + ' not found in .v8-project.json')
        }
    } elseif ($Database) {
        $record = $Database.repository
    }
    $path = if ($RepositoryPath) { $RepositoryPath } elseif ($record -and $record.path) { [string]$record.path } else { '' }
    $user = if ($RepositoryUser) { $RepositoryUser } elseif ($record -and $record.user) { [string]$record.user } else { '' }
    $password = if ($RepositoryPassword) { $RepositoryPassword } elseif ($record -and $record.password) { [string]$record.password } else { '' }
    if ($NeedsExtensionRepository -and -not $Extension) {
        Fail '-Extension is required when comparing ExtensionConfigurationRepository'
    }
    if ($NeedsRepository -and -not $path) {
        Fail 'repository comparison requires -RepositoryPath or a repository.path entry in .v8-project.json'
    }
    if ($user -like 'secret://*') {
        Fail '-RepositoryUser must be a literal login; secret references are supported only for passwords'
    }
    return [pscustomobject]@{ Path = $path; User = $user; Password = (Resolve-Password $password) }
}

function Resolve-V8Path([string]$Explicit, $Project, $Database) {
    $path = $Explicit
    if (-not $path) {
        if ($Database -and $Database.v8path) { $path = [string]$Database.v8path }
        elseif ($Project -and $Project.v8path) { $path = [string]$Project.v8path }
    }
    if (-not $path) {
        $candidates = @(
            Get-ChildItem 'C:\Program Files\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
            Get-ChildItem 'C:\Program Files (x86)\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
        ) | Sort-Object { try { [version]$_.Directory.Parent.Name } catch { [version]'0.0' } } -Descending
        if ($candidates.Count -gt 0) {
            $path = $candidates[0].FullName
            Write-Host ('Auto-selected platform: ' + $path)
        } else { Fail '1C executable not found. Specify -V8Path' }
    }
    if (Test-Path -LiteralPath $path -PathType Container) { $path = Join-Path $path '1cv8.exe' }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Fail ('1C executable not found at ' + $path) }
    if ((Split-Path $path -Leaf) -match '^ibcmd') {
        Fail 'db-compare-cfg requires 1cv8.exe (Designer); ibcmd does not support /CompareCfg'
    }
    return $path
}

function Secure-Enabled($Project, $Database) {
    if ($Database -and $Database.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Database.secureCommandLine -is [bool]) { return $Database.secureCommandLine }
        Fail 'secureCommandLine in databases[] must be a JSON boolean (true/false)'
    }
    if ($Project -and $Project.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Project.secureCommandLine -is [bool]) { return $Project.secureCommandLine }
        Fail 'secureCommandLine in .v8-project.json must be a JSON boolean (true/false)'
    }
    return $false
}

function Quote-IfNeeded([string]$Value) {
    if ($Value -match '[\s"]' -and -not $Value.Contains('"')) { return '"' + $Value + '"' }
    return $Value
}
function Quote-Text([string]$Value) { return '"' + $Value.Replace('"','""') + '"' }

function Mask-Arguments([string[]]$Arguments) {
    $out = @()
    $hideNext = $false
    foreach ($token in $Arguments) {
        if ($hideNext) { $out += '***'; $hideNext = $false }
        elseif ($token -ieq '/P' -or $token -ieq '/N') { $out += $token; $hideNext = $true }
        elseif ($token.StartsWith('/ConfigurationRepositoryP', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryP***' }
        elseif ($token.StartsWith('/ConfigurationRepositoryN', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryN***' }
        elseif ($token.StartsWith('/P', [StringComparison]::OrdinalIgnoreCase) -or
                $token.StartsWith('/N', [StringComparison]::OrdinalIgnoreCase)) { $out += ($token.Substring(0,2) + '***') }
        else { $out += $token }
    }
    return $out
}

function Build-Launch([string[]]$Arguments, [bool]$Secure) {
    $display = (Mask-Arguments $Arguments) -join ' '
    if (-not $Secure) { return [pscustomobject]@{ Arguments = $Arguments; Display = $display; CommandFile = $null; Projection = $null } }
    $line = $Arguments -join ' '
    if ($line.IndexOf([char]10) -ge 0 -or $line.IndexOf([char]13) -ge 0 -or $line.IndexOf([char]0) -ge 0) {
        Fail 'the platform command contains a line break or NUL; a /@ file is one line'
    }
    $dir = Join-Path ([IO.Path]::GetTempPath()) ('1c-secure-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    try {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            [System.Security.Principal.WindowsIdentity]::GetCurrent().User,
            'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
        Set-Acl -Path $dir -AclObject $acl
        $codePage = [System.Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage
        if ($codePage -eq 65001) {
            $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        } else {
            $encoding = [System.Text.Encoding]::GetEncoding(
                $codePage, [System.Text.EncoderFallback]::ExceptionFallback,
                [System.Text.DecoderFallback]::ExceptionFallback)
        }
        $commandFile = Join-Path $dir 'command.txt'
        [System.IO.File]::WriteAllText($commandFile, $line, $encoding)
        if ([System.IO.File]::ReadAllText($commandFile, $encoding) -ne $line) { throw 'read-back differs from command' }
    } catch {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
        Fail ('cannot prepare secure /@ file: ' + $_.Exception.Message)
    }
    $commandFile = Join-Path $dir 'command.txt'
    return [pscustomobject]@{ Arguments = @('/@"' + $commandFile + '"'); Display = '/@"' + $commandFile + '"'; CommandFile = $commandFile; Projection = $display }
}

function Remove-Launch($Plan) {
    if ($Plan -and $Plan.CommandFile) {
        Remove-Item -LiteralPath (Split-Path $Plan.CommandFile -Parent) -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Decode-PlatformBytes([byte[]]$Bytes) {
    if (-not $Bytes -or $Bytes.Length -eq 0) { return '' }
    try {
        $strict = New-Object System.Text.UTF8Encoding($false, $true)
        return $strict.GetString($Bytes)
    } catch { return [System.Text.Encoding]::GetEncoding(866).GetString($Bytes) }
}

function Invoke-Platform([string]$Exe, [string[]]$Arguments, [string]$TempDir) {
    $stdoutFile = Join-Path $TempDir 'stdout.bin'
    $stderrFile = Join-Path $TempDir 'stderr.bin'
    $proc = Start-Process -FilePath $Exe -ArgumentList ($Arguments -join ' ') -Wait -PassThru -NoNewWindow -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile
    $stdout = if (Test-Path $stdoutFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stdoutFile)) } else { '' }
    $stderr = if (Test-Path $stderrFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stderrFile)) } else { '' }
    return [pscustomobject]@{ ExitCode = $proc.ExitCode; Output = (($stdout + [Environment]::NewLine + $stderr).Trim()) }
}

function Test-CompareSide([string]$Label, [string]$Type, [string]$Name, [string]$File, [string]$Version) {
    $nameTypes = @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')
    $versionTypes = @('ConfigurationRepository','ExtensionConfigurationRepository')
    if (-not $Type) { Fail ('specify -' + $Label + 'ConfigurationType') }
    if ($nameTypes -contains $Type -and -not $Name) { Fail ('-' + $Label + 'Name is required for ' + $Type) }
    if ($versionTypes -contains $Type -and -not $Version) { Fail ('-' + $Label + 'Version is required for ' + $Type) }
    if ($Type -eq 'File' -and -not $File) { Fail ('-' + $Label + 'File is required when configuration type is File') }
    if ($Type -ne 'File' -and $File) { Fail ('-' + $Label + 'File is only valid when configuration type is File') }
    if (($nameTypes -notcontains $Type) -and $Name) { Fail ('-' + $Label + 'Name is not used with ' + $Type) }
    if (($versionTypes -notcontains $Type) -and $Version) { Fail ('-' + $Label + 'Version is not used with ' + $Type) }
    if ($File -and -not (Test-Path -LiteralPath $File -PathType Leaf)) { Fail ('-' + $Label + 'File not found: ' + $File) }
}

$TempDir = $null
$Plan = $null
$FinalExitCode = 1
try {
    $V8Path = Clean-Path $V8Path '-V8Path'
    $InfoBasePath = Clean-Path $InfoBasePath '-InfoBasePath'
    $FirstFile = Clean-Path $FirstFile '-FirstFile'
    $SecondFile = Clean-Path $SecondFile '-SecondFile'
    $Objects = Clean-Path $Objects '-Objects'
    $ReportFile = Clean-Path $ReportFile '-ReportFile'
    $RepositoryPath = Clean-Path $RepositoryPath '-RepositoryPath'

    $ProjectFile = Find-ProjectFile
    $ProjectRoot = (Get-Location).ProviderPath
    if ($ProjectFile) { $ProjectRoot = Split-Path $ProjectFile -Parent }
    if ($InfoBasePath) { $InfoBasePath = Work-Path $InfoBasePath $ProjectRoot }
    foreach ($pathName in @('FirstFile','SecondFile','Objects','ReportFile')) {
        $value = Get-Variable -Name $pathName -ValueOnly
        if ($value) { Set-Variable -Name $pathName -Value (Work-Path $value (Get-Location).ProviderPath) }
    }

    if ($InfoBasePath -and ($InfoBaseServer -or $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if (([bool]$InfoBaseServer) -ne ([bool]$InfoBaseRef)) { Fail 'specify both -InfoBaseServer and -InfoBaseRef' }
    if (-not $InfoBasePath -and -not ($InfoBaseServer -and $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if ($InfoBasePath -and -not (Test-Path -LiteralPath (Join-Path $InfoBasePath '1Cv8.1CD') -PathType Leaf)) {
        Fail ('information base not found at ' + $InfoBasePath + ' (no 1Cv8.1CD)')
    }
    if ($Objects -and -not (Test-Path -LiteralPath $Objects -PathType Leaf)) { Fail ('-Objects not found: ' + $Objects) }
    Test-CompareSide 'First' $FirstConfigurationType $FirstName $FirstFile $FirstVersion
    Test-CompareSide 'Second' $SecondConfigurationType $SecondName $SecondFile $SecondVersion
    foreach ($token in $AdditionalV8Arguments) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs)') {
            Fail ('AdditionalV8Arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }

    $Project = Read-Project
    $Database = Find-ProjectDatabase $Project $ProjectFile
    if ($Database) {
        if (-not $UserName -and $Database.user) { $UserName = [string]$Database.user }
        if (-not $Password -and $Database.password) { $Password = [string]$Database.password }
    }
    if ($UserName -like 'secret://*') { Fail '-UserName must be a literal login; secret references are supported only for -Password' }
    $Password = Resolve-Password $Password
    $NeedsExtensionRepository = ($FirstConfigurationType -eq 'ExtensionConfigurationRepository' -or $SecondConfigurationType -eq 'ExtensionConfigurationRepository')
    $NeedsRepository = ($NeedsExtensionRepository -or $FirstConfigurationType -eq 'ConfigurationRepository' -or $SecondConfigurationType -eq 'ConfigurationRepository')
    $Repository = Resolve-RepositorySettings $Database $NeedsRepository $NeedsExtensionRepository
    $V8Path = Resolve-V8Path $V8Path $Project $Database
    $Secure = Secure-Enabled $Project $Database

    if (-not $ReportFile) {
        $extension = if ($ReportFormat -eq 'mxl') { '.mxl' } else { '.txt' }
        $ReportFile = Join-Path ([IO.Path]::GetTempPath()) ('1c_compare_cfg_' + [guid]::NewGuid().ToString('N') + $extension)
    } else {
        $parent = Split-Path $ReportFile -Parent
        if ($parent -and -not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    }
    foreach ($inputPath in @($FirstFile,$SecondFile,$Objects)) {
        if ($inputPath -and (Same-Path $ReportFile $inputPath)) {
            Fail '-ReportFile must not overwrite -FirstFile, -SecondFile, or -Objects'
        }
    }
    if (Test-Path -LiteralPath $ReportFile -PathType Leaf) {
        Remove-Item -LiteralPath $ReportFile -Force
    }

    $arguments = @('DESIGNER')
    if ($InfoBasePath) { $arguments += '/F', (Quote-IfNeeded $InfoBasePath) }
    else { $arguments += '/S', (Quote-Text ($InfoBaseServer + '/' + $InfoBaseRef)) }
    if ($UserName) { $arguments += '/N' + (Quote-Text $UserName) }
    if ($Password) { $arguments += '/P' + (Quote-Text $Password) }
    if ($Repository.Path) {
        $arguments += '/ConfigurationRepositoryF' + (Quote-Text $Repository.Path)
        if ($Repository.User) { $arguments += '/ConfigurationRepositoryN' + (Quote-Text $Repository.User) }
        if ($Repository.Password) { $arguments += '/ConfigurationRepositoryP' + (Quote-Text $Repository.Password) }
    }
    $arguments += '/DisableStartupDialogs', '/CompareCfg'
    if ($Extension) { $arguments += '-Extension', (Quote-IfNeeded $Extension) }
    foreach ($side in @(
        @{ Label='First'; Type=$FirstConfigurationType; Name=$FirstName; File=$FirstFile; Version=$FirstVersion },
        @{ Label='Second'; Type=$SecondConfigurationType; Name=$SecondName; File=$SecondFile; Version=$SecondVersion }
    )) {
        $arguments += ('-' + $side.Label + 'ConfigurationType'), $side.Type
        if ($side.Type -eq 'File') { $arguments += ('-' + $side.Label + 'File'), (Quote-IfNeeded $side.File) }
        elseif ($side.Type -in @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')) {
            $arguments += ('-' + $side.Label + 'Name'), (Quote-IfNeeded $side.Name)
        } elseif ($side.Type -in @('ConfigurationRepository','ExtensionConfigurationRepository')) {
            $arguments += ('-' + $side.Label + 'Version'), (Quote-IfNeeded $side.Version)
        }
    }
    if ($MappingRule) { $arguments += '-MappingRule', $MappingRule }
    if ($Objects) { $arguments += '-Objects', (Quote-IfNeeded $Objects) }
    $arguments += '-ReportType', $ReportType, '-ReportFormat', $ReportFormat, '-ReportFile', (Quote-IfNeeded $ReportFile)
    if ($IncludeChangedObjects) { $arguments += '-IncludeChangedObjects' }
    if ($IncludeDeletedObjects) { $arguments += '-IncludeDeletedObjects' }
    if ($IncludeAddedObjects) { $arguments += '-IncludeAddedObjects' }

    $ProjectArgs = @()
    if ($Database -and $Database.v8args) { $ProjectArgs = @($Database.v8args) }
    elseif ($Project -and $Project.v8args) { $ProjectArgs = @($Project.v8args) }
    foreach ($token in (@($ProjectArgs) + @($AdditionalV8Arguments))) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs|configurationrepositoryf|configurationrepositoryn|configurationrepositoryp)' -or $token -match '^-extension(?:$|=)') {
            Fail ('arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }
    $arguments += @($ProjectArgs | ForEach-Object { Quote-IfNeeded ([string]$_) })
    $arguments += @($AdditionalV8Arguments | ForEach-Object { Quote-IfNeeded $_ })

    $TempDir = Join-Path ([IO.Path]::GetTempPath()) ('db_compare_cfg_' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $TempDir -Force | Out-Null
    $LogFile = Join-Path $TempDir 'designer.log'
    $arguments += '/Out', (Quote-IfNeeded $LogFile)
    $Plan = Build-Launch $arguments $Secure
    Write-Host ('Running: 1cv8.exe ' + $Plan.Display)
    if ($Plan.CommandFile) { Write-Host ('Command: ' + $Plan.Projection) }

    $Result = Invoke-Platform $V8Path $Plan.Arguments $TempDir
    $Log = if (Test-Path -LiteralPath $LogFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($LogFile)) } else { '' }
    if ($Log) {
        Write-Host '--- Log ---'
        Write-Host $Log.TrimEnd()
        Write-Host '--- End ---'
    }
    if ($Result.Output) {
        Write-Host '--- Вывод платформы ---'
        Write-Host $Result.Output
        Write-Host '--- End ---'
    }
    if ($Result.ExitCode -ne 0) {
        Write-Host ('Error: configuration comparison failed (code: ' + $Result.ExitCode + ')') -ForegroundColor Red
        $FinalExitCode = $Result.ExitCode
    } elseif (-not (Test-Path -LiteralPath $ReportFile -PathType Leaf) -or (Get-Item -LiteralPath $ReportFile).Length -eq 0) {
        Write-Host 'Error: Designer returned exit code 0 but did not create the comparison report' -ForegroundColor Red
        $FinalExitCode = 1
    } else {
        Write-Host 'Configuration comparison completed successfully' -ForegroundColor Green
        Write-Host ('Report: ' + $ReportFile)
        Write-Host ('Format: ' + $ReportFormat + '; mode: ' + $Mode.ToLowerInvariant())
        Write-Host ('Report size: ' + (Get-Item -LiteralPath $ReportFile).Length + ' bytes')
        Write-Host 'Read the report file using the requested mode before presenting the comparison.'
        $FinalExitCode = 0
    }
} catch {
    Write-Host ('Error: ' + $_.Exception.Message) -ForegroundColor Red
    $FinalExitCode = 1
} finally {
    Remove-Launch $Plan
    if ($TempDir -and (Test-Path -LiteralPath $TempDir)) {
        Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $FinalExitCode
) {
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


function Clean-Path([string]$Value, [string]$Label) {
    if (-not $Value) { return $Value }
    $v = $Value.Trim()
    if ($v.Length -ge 2 -and $v[0] -eq $v[$v.Length - 1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
        $v = $v.Substring(1, $v.Length - 2).Trim()
    }
    if ($v -match '^[A-Za-z]:(?![\\/])') { Fail ($Label + ' must be an absolute path, not drive-relative') }
    if ($v.Contains('"')) { Fail ($Label + ' contains a quote character') }
    return $v
}

function Work-Path([string]$Path, [string]$Base) {
    if (-not $Path) { return $Path }
    if ($Path -notmatch '^([A-Za-z]:[\\/]|[\\/]{2})') {
        $Path = [System.IO.Path]::GetFullPath((Join-Path $Base $Path))
    } else {
        $Path = [System.IO.Path]::GetFullPath($Path)
    }
    while ($Path.Length -gt 3 -and ($Path[$Path.Length - 1] -eq '\' -or $Path[$Path.Length - 1] -eq '/')) {
        $Path = $Path.Substring(0, $Path.Length - 1)
    }
    return $Path
}

function Find-ProjectFile {
    $dir = (Get-Location).ProviderPath
    for ($i = 0; $i -lt 30 -and $dir; $i++) {
        $candidate = Join-Path $dir '.v8-project.json'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        $parent = [System.IO.Directory]::GetParent($dir)
        if (-not $parent) { break }
        $dir = $parent.FullName
    }
    return $null
}

function Read-Project {
    $file = Find-ProjectFile
    if (-not $file) { return $null }
    try { return (Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json) }
    catch { Fail ('cannot parse ' + $file + ': ' + $_.Exception.Message) }
}

function Same-Path([string]$A, [string]$B) {
    if (-not $A -or -not $B) { return $false }
    try {
        return ([System.IO.Path]::GetFullPath($A).TrimEnd('\','/')).Equals(
            [System.IO.Path]::GetFullPath($B).TrimEnd('\','/'),
            [System.StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}

function Find-ProjectDatabase($Project, [string]$ProjectFile) {
    if (-not $Project -or -not $Project.databases -or -not $ProjectFile) { return $null }
    foreach ($db in $Project.databases) {
        if ($InfoBasePath -and $db.path) {
            $candidate = Join-Path (Split-Path $ProjectFile -Parent) ([string]$db.path)
            if (Same-Path $candidate $InfoBasePath) { return $db }
        }
        if ($InfoBaseServer -and $InfoBaseRef -and $db.server -and $db.ref) {
            if ($db.server.Equals($InfoBaseServer, [StringComparison]::OrdinalIgnoreCase) -and
                $db.ref.Equals($InfoBaseRef, [StringComparison]::OrdinalIgnoreCase)) { return $db }
        }
    }
    return $null
}

function Resolve-Password([string]$Value) {
    return (Resolve-SecretValue $Value)
}


function Resolve-RepositorySettings($Database, [bool]$NeedsRepository, [bool]$NeedsExtensionRepository) {
    $record = $null
    if ($Extension) {
        if ($Database -and $Database.extensions) {
            foreach ($item in $Database.extensions) {
                if ($item.name -and $item.name.Equals($Extension, [StringComparison]::OrdinalIgnoreCase)) {
                    $record = $item.repository
                    break
                }
            }
        }
        if ($NeedsExtensionRepository -and -not $record) {
            Fail ('repository settings for extension ' + $Extension + ' not found in .v8-project.json')
        }
    } elseif ($Database) {
        $record = $Database.repository
    }
    $path = if ($RepositoryPath) { $RepositoryPath } elseif ($record -and $record.path) { [string]$record.path } else { '' }
    $user = if ($RepositoryUser) { $RepositoryUser } elseif ($record -and $record.user) { [string]$record.user } else { '' }
    $password = if ($RepositoryPassword) { $RepositoryPassword } elseif ($record -and $record.password) { [string]$record.password } else { '' }
    if ($NeedsExtensionRepository -and -not $Extension) {
        Fail '-Extension is required when comparing ExtensionConfigurationRepository'
    }
    if ($NeedsRepository -and -not $path) {
        Fail 'repository comparison requires -RepositoryPath or a repository.path entry in .v8-project.json'
    }
    if ($user -like 'secret://*') {
        Fail '-RepositoryUser must be a literal login; secret references are supported only for passwords'
    }
    return [pscustomobject]@{ Path = $path; User = $user; Password = (Resolve-Password $password) }
}

function Resolve-V8Path([string]$Explicit, $Project, $Database) {
    $path = $Explicit
    if (-not $path) {
        if ($Database -and $Database.v8path) { $path = [string]$Database.v8path }
        elseif ($Project -and $Project.v8path) { $path = [string]$Project.v8path }
    }
    if (-not $path) {
        $candidates = @(
            Get-ChildItem 'C:\Program Files\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
            Get-ChildItem 'C:\Program Files (x86)\1cv8\*\bin\1cv8.exe' -ErrorAction SilentlyContinue
        ) | Sort-Object { try { [version]$_.Directory.Parent.Name } catch { [version]'0.0' } } -Descending
        if ($candidates.Count -gt 0) {
            $path = $candidates[0].FullName
            Write-Host ('Auto-selected platform: ' + $path)
        } else { Fail '1C executable not found. Specify -V8Path' }
    }
    if (Test-Path -LiteralPath $path -PathType Container) { $path = Join-Path $path '1cv8.exe' }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Fail ('1C executable not found at ' + $path) }
    if ((Split-Path $path -Leaf) -match '^ibcmd') {
        Fail 'db-compare-cfg requires 1cv8.exe (Designer); ibcmd does not support /CompareCfg'
    }
    return $path
}

function Secure-Enabled($Project, $Database) {
    if ($Database -and $Database.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Database.secureCommandLine -is [bool]) { return $Database.secureCommandLine }
        Fail 'secureCommandLine in databases[] must be a JSON boolean (true/false)'
    }
    if ($Project -and $Project.PSObject.Properties.Name -contains 'secureCommandLine') {
        if ($Project.secureCommandLine -is [bool]) { return $Project.secureCommandLine }
        Fail 'secureCommandLine in .v8-project.json must be a JSON boolean (true/false)'
    }
    return $false
}

function Quote-IfNeeded([string]$Value) {
    if ($Value -match '[\s"]' -and -not $Value.Contains('"')) { return '"' + $Value + '"' }
    return $Value
}
function Quote-Text([string]$Value) { return '"' + $Value.Replace('"','""') + '"' }

function Mask-Arguments([string[]]$Arguments) {
    $out = @()
    $hideNext = $false
    foreach ($token in $Arguments) {
        if ($hideNext) { $out += '***'; $hideNext = $false }
        elseif ($token -ieq '/P' -or $token -ieq '/N') { $out += $token; $hideNext = $true }
        elseif ($token.StartsWith('/ConfigurationRepositoryP', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryP***' }
        elseif ($token.StartsWith('/ConfigurationRepositoryN', [StringComparison]::OrdinalIgnoreCase)) { $out += '/ConfigurationRepositoryN***' }
        elseif ($token.StartsWith('/P', [StringComparison]::OrdinalIgnoreCase) -or
                $token.StartsWith('/N', [StringComparison]::OrdinalIgnoreCase)) { $out += ($token.Substring(0,2) + '***') }
        else { $out += $token }
    }
    return $out
}

function Build-Launch([string[]]$Arguments, [bool]$Secure) {
    $display = (Mask-Arguments $Arguments) -join ' '
    if (-not $Secure) { return [pscustomobject]@{ Arguments = $Arguments; Display = $display; CommandFile = $null; Projection = $null } }
    $line = $Arguments -join ' '
    if ($line.IndexOf([char]10) -ge 0 -or $line.IndexOf([char]13) -ge 0 -or $line.IndexOf([char]0) -ge 0) {
        Fail 'the platform command contains a line break or NUL; a /@ file is one line'
    }
    $dir = Join-Path ([IO.Path]::GetTempPath()) ('1c-secure-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    try {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            [System.Security.Principal.WindowsIdentity]::GetCurrent().User,
            'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
        Set-Acl -Path $dir -AclObject $acl
        $codePage = [System.Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage
        if ($codePage -eq 65001) {
            $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        } else {
            $encoding = [System.Text.Encoding]::GetEncoding(
                $codePage, [System.Text.EncoderFallback]::ExceptionFallback,
                [System.Text.DecoderFallback]::ExceptionFallback)
        }
        $commandFile = Join-Path $dir 'command.txt'
        [System.IO.File]::WriteAllText($commandFile, $line, $encoding)
        if ([System.IO.File]::ReadAllText($commandFile, $encoding) -ne $line) { throw 'read-back differs from command' }
    } catch {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
        Fail ('cannot prepare secure /@ file: ' + $_.Exception.Message)
    }
    $commandFile = Join-Path $dir 'command.txt'
    return [pscustomobject]@{ Arguments = @('/@"' + $commandFile + '"'); Display = '/@"' + $commandFile + '"'; CommandFile = $commandFile; Projection = $display }
}

function Remove-Launch($Plan) {
    if ($Plan -and $Plan.CommandFile) {
        Remove-Item -LiteralPath (Split-Path $Plan.CommandFile -Parent) -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Decode-PlatformBytes([byte[]]$Bytes) {
    if (-not $Bytes -or $Bytes.Length -eq 0) { return '' }
    try {
        $strict = New-Object System.Text.UTF8Encoding($false, $true)
        return $strict.GetString($Bytes)
    } catch { return [System.Text.Encoding]::GetEncoding(866).GetString($Bytes) }
}

function Invoke-Platform([string]$Exe, [string[]]$Arguments, [string]$TempDir) {
    $stdoutFile = Join-Path $TempDir 'stdout.bin'
    $stderrFile = Join-Path $TempDir 'stderr.bin'
    $proc = Start-Process -FilePath $Exe -ArgumentList ($Arguments -join ' ') -Wait -PassThru -NoNewWindow -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile
    $stdout = if (Test-Path $stdoutFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stdoutFile)) } else { '' }
    $stderr = if (Test-Path $stderrFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($stderrFile)) } else { '' }
    return [pscustomobject]@{ ExitCode = $proc.ExitCode; Output = (($stdout + [Environment]::NewLine + $stderr).Trim()) }
}

function Test-CompareSide([string]$Label, [string]$Type, [string]$Name, [string]$File, [string]$Version) {
    $nameTypes = @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')
    $versionTypes = @('ConfigurationRepository','ExtensionConfigurationRepository')
    if (-not $Type) { Fail ('specify -' + $Label + 'ConfigurationType') }
    if ($nameTypes -contains $Type -and -not $Name) { Fail ('-' + $Label + 'Name is required for ' + $Type) }
    if ($versionTypes -contains $Type -and -not $Version) { Fail ('-' + $Label + 'Version is required for ' + $Type) }
    if ($Type -eq 'File' -and -not $File) { Fail ('-' + $Label + 'File is required when configuration type is File') }
    if ($Type -ne 'File' -and $File) { Fail ('-' + $Label + 'File is only valid when configuration type is File') }
    if (($nameTypes -notcontains $Type) -and $Name) { Fail ('-' + $Label + 'Name is not used with ' + $Type) }
    if (($versionTypes -notcontains $Type) -and $Version) { Fail ('-' + $Label + 'Version is not used with ' + $Type) }
    if ($File -and -not (Test-Path -LiteralPath $File -PathType Leaf)) { Fail ('-' + $Label + 'File not found: ' + $File) }
}

$TempDir = $null
$Plan = $null
$FinalExitCode = 1
try {
    $V8Path = Clean-Path $V8Path '-V8Path'
    $InfoBasePath = Clean-Path $InfoBasePath '-InfoBasePath'
    $FirstFile = Clean-Path $FirstFile '-FirstFile'
    $SecondFile = Clean-Path $SecondFile '-SecondFile'
    $Objects = Clean-Path $Objects '-Objects'
    $ReportFile = Clean-Path $ReportFile '-ReportFile'
    $RepositoryPath = Clean-Path $RepositoryPath '-RepositoryPath'

    $ProjectFile = Find-ProjectFile
    $ProjectRoot = (Get-Location).ProviderPath
    if ($ProjectFile) { $ProjectRoot = Split-Path $ProjectFile -Parent }
    if ($InfoBasePath) { $InfoBasePath = Work-Path $InfoBasePath $ProjectRoot }
    foreach ($pathName in @('FirstFile','SecondFile','Objects','ReportFile')) {
        $value = Get-Variable -Name $pathName -ValueOnly
        if ($value) { Set-Variable -Name $pathName -Value (Work-Path $value (Get-Location).ProviderPath) }
    }

    if ($InfoBasePath -and ($InfoBaseServer -or $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if (([bool]$InfoBaseServer) -ne ([bool]$InfoBaseRef)) { Fail 'specify both -InfoBaseServer and -InfoBaseRef' }
    if (-not $InfoBasePath -and -not ($InfoBaseServer -and $InfoBaseRef)) { Fail 'specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef' }
    if ($InfoBasePath -and -not (Test-Path -LiteralPath (Join-Path $InfoBasePath '1Cv8.1CD') -PathType Leaf)) {
        Fail ('information base not found at ' + $InfoBasePath + ' (no 1Cv8.1CD)')
    }
    if ($Objects -and -not (Test-Path -LiteralPath $Objects -PathType Leaf)) { Fail ('-Objects not found: ' + $Objects) }
    Test-CompareSide 'First' $FirstConfigurationType $FirstName $FirstFile $FirstVersion
    Test-CompareSide 'Second' $SecondConfigurationType $SecondName $SecondFile $SecondVersion
    foreach ($token in $AdditionalV8Arguments) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs)') {
            Fail ('AdditionalV8Arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }

    $Project = Read-Project
    $Database = Find-ProjectDatabase $Project $ProjectFile
    if ($Database) {
        if (-not $UserName -and $Database.user) { $UserName = [string]$Database.user }
        if (-not $Password -and $Database.password) { $Password = [string]$Database.password }
    }
    if ($UserName -like 'secret://*') { Fail '-UserName must be a literal login; secret references are supported only for -Password' }
    $Password = Resolve-Password $Password
    $NeedsExtensionRepository = ($FirstConfigurationType -eq 'ExtensionConfigurationRepository' -or $SecondConfigurationType -eq 'ExtensionConfigurationRepository')
    $NeedsRepository = ($NeedsExtensionRepository -or $FirstConfigurationType -eq 'ConfigurationRepository' -or $SecondConfigurationType -eq 'ConfigurationRepository')
    $Repository = Resolve-RepositorySettings $Database $NeedsRepository $NeedsExtensionRepository
    $V8Path = Resolve-V8Path $V8Path $Project $Database
    $Secure = Secure-Enabled $Project $Database

    if (-not $ReportFile) {
        $extension = if ($ReportFormat -eq 'mxl') { '.mxl' } else { '.txt' }
        $ReportFile = Join-Path ([IO.Path]::GetTempPath()) ('1c_compare_cfg_' + [guid]::NewGuid().ToString('N') + $extension)
    } else {
        $parent = Split-Path $ReportFile -Parent
        if ($parent -and -not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    }
    foreach ($inputPath in @($FirstFile,$SecondFile,$Objects)) {
        if ($inputPath -and (Same-Path $ReportFile $inputPath)) {
            Fail '-ReportFile must not overwrite -FirstFile, -SecondFile, or -Objects'
        }
    }
    if (Test-Path -LiteralPath $ReportFile -PathType Leaf) {
        Remove-Item -LiteralPath $ReportFile -Force
    }

    $arguments = @('DESIGNER')
    if ($InfoBasePath) { $arguments += '/F', (Quote-IfNeeded $InfoBasePath) }
    else { $arguments += '/S', (Quote-Text ($InfoBaseServer + '/' + $InfoBaseRef)) }
    if ($UserName) { $arguments += '/N' + (Quote-Text $UserName) }
    if ($Password) { $arguments += '/P' + (Quote-Text $Password) }
    if ($Repository.Path) {
        $arguments += '/ConfigurationRepositoryF' + (Quote-Text $Repository.Path)
        if ($Repository.User) { $arguments += '/ConfigurationRepositoryN' + (Quote-Text $Repository.User) }
        if ($Repository.Password) { $arguments += '/ConfigurationRepositoryP' + (Quote-Text $Repository.Password) }
    }
    $arguments += '/DisableStartupDialogs', '/CompareCfg'
    if ($Extension) { $arguments += '-Extension', (Quote-IfNeeded $Extension) }
    foreach ($side in @(
        @{ Label='First'; Type=$FirstConfigurationType; Name=$FirstName; File=$FirstFile; Version=$FirstVersion },
        @{ Label='Second'; Type=$SecondConfigurationType; Name=$SecondName; File=$SecondFile; Version=$SecondVersion }
    )) {
        $arguments += ('-' + $side.Label + 'ConfigurationType'), $side.Type
        if ($side.Type -eq 'File') { $arguments += ('-' + $side.Label + 'File'), (Quote-IfNeeded $side.File) }
        elseif ($side.Type -in @('VendorConfiguration','ExtensionConfiguration','ExtensionDBConfiguration')) {
            $arguments += ('-' + $side.Label + 'Name'), (Quote-IfNeeded $side.Name)
        } elseif ($side.Type -in @('ConfigurationRepository','ExtensionConfigurationRepository')) {
            $arguments += ('-' + $side.Label + 'Version'), (Quote-IfNeeded $side.Version)
        }
    }
    if ($MappingRule) { $arguments += '-MappingRule', $MappingRule }
    if ($Objects) { $arguments += '-Objects', (Quote-IfNeeded $Objects) }
    $arguments += '-ReportType', $ReportType, '-ReportFormat', $ReportFormat, '-ReportFile', (Quote-IfNeeded $ReportFile)
    if ($IncludeChangedObjects) { $arguments += '-IncludeChangedObjects' }
    if ($IncludeDeletedObjects) { $arguments += '-IncludeDeletedObjects' }
    if ($IncludeAddedObjects) { $arguments += '-IncludeAddedObjects' }

    $ProjectArgs = @()
    if ($Database -and $Database.v8args) { $ProjectArgs = @($Database.v8args) }
    elseif ($Project -and $Project.v8args) { $ProjectArgs = @($Project.v8args) }
    foreach ($token in (@($ProjectArgs) + @($AdditionalV8Arguments))) {
        if ($token -match '^/(f|s|n|p|out|comparecfg|disablestartupdialogs|configurationrepositoryf|configurationrepositoryn|configurationrepositoryp)' -or $token -match '^-extension(?:$|=)') {
            Fail ('arguments cannot override a parameter owned by the skill: ' + $token)
        }
    }
    $arguments += @($ProjectArgs | ForEach-Object { Quote-IfNeeded ([string]$_) })
    $arguments += @($AdditionalV8Arguments | ForEach-Object { Quote-IfNeeded $_ })

    $TempDir = Join-Path ([IO.Path]::GetTempPath()) ('db_compare_cfg_' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $TempDir -Force | Out-Null
    $LogFile = Join-Path $TempDir 'designer.log'
    $arguments += '/Out', (Quote-IfNeeded $LogFile)
    $Plan = Build-Launch $arguments $Secure
    Write-Host ('Running: 1cv8.exe ' + $Plan.Display)
    if ($Plan.CommandFile) { Write-Host ('Command: ' + $Plan.Projection) }

    $Result = Invoke-Platform $V8Path $Plan.Arguments $TempDir
    $Log = if (Test-Path -LiteralPath $LogFile) { Decode-PlatformBytes ([IO.File]::ReadAllBytes($LogFile)) } else { '' }
    if ($Log) {
        Write-Host '--- Log ---'
        Write-Host $Log.TrimEnd()
        Write-Host '--- End ---'
    }
    if ($Result.Output) {
        Write-Host '--- Вывод платформы ---'
        Write-Host $Result.Output
        Write-Host '--- End ---'
    }
    if ($Result.ExitCode -ne 0) {
        Write-Host ('Error: configuration comparison failed (code: ' + $Result.ExitCode + ')') -ForegroundColor Red
        $FinalExitCode = $Result.ExitCode
    } elseif (-not (Test-Path -LiteralPath $ReportFile -PathType Leaf) -or (Get-Item -LiteralPath $ReportFile).Length -eq 0) {
        Write-Host 'Error: Designer returned exit code 0 but did not create the comparison report' -ForegroundColor Red
        $FinalExitCode = 1
    } else {
        Write-Host 'Configuration comparison completed successfully' -ForegroundColor Green
        Write-Host ('Report: ' + $ReportFile)
        Write-Host ('Format: ' + $ReportFormat + '; mode: ' + $Mode.ToLowerInvariant())
        Write-Host ('Report size: ' + (Get-Item -LiteralPath $ReportFile).Length + ' bytes')
        Write-Host 'Read the report file using the requested mode before presenting the comparison.'
        $FinalExitCode = 0
    }
} catch {
    Write-Host ('Error: ' + $_.Exception.Message) -ForegroundColor Red
    $FinalExitCode = 1
} finally {
    Remove-Launch $Plan
    if ($TempDir -and (Test-Path -LiteralPath $TempDir)) {
        Remove-Item -LiteralPath $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $FinalExitCode
