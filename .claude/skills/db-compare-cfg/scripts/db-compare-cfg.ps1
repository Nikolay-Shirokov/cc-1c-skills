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
    if (-not $Value -or -not $Value.StartsWith('secret://', [StringComparison]::Ordinal)) { return $Value }
    if (-not $Value.StartsWith('secret://env/', [StringComparison]::Ordinal)) {
        Fail 'only secret://env/NAME password references are supported by db-compare-cfg'
    }
    $name = $Value.Substring('secret://env/'.Length)
    if (-not $name -or $name.Contains('/') -or -not (Test-Path ('Env:' + $name))) {
        Fail ('password environment variable for ' + $Value + ' is not set')
    }
    return [Environment]::GetEnvironmentVariable($name)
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
