# meta-remove v1.16 — Remove metadata object from 1C configuration dump
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
[CmdletBinding(PositionalBinding=$false)]
param(
	[Parameter(Mandatory)]
	[string]$ConfigDir,

	[Parameter(Mandatory)]
	[string]$Object,

	[switch]$DryRun,

	[switch]$KeepFiles,

	[switch]$Force
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# --- Type → plural directory mapping ---

$typePluralMap = @{
	"Catalog"                    = "Catalogs"
	"Document"                   = "Documents"
	"Enum"                       = "Enums"
	"Constant"                   = "Constants"
	"InformationRegister"        = "InformationRegisters"
	"AccumulationRegister"       = "AccumulationRegisters"
	"AccountingRegister"         = "AccountingRegisters"
	"CalculationRegister"        = "CalculationRegisters"
	"ChartOfAccounts"            = "ChartsOfAccounts"
	"ChartOfCharacteristicTypes" = "ChartsOfCharacteristicTypes"
	"ChartOfCalculationTypes"    = "ChartsOfCalculationTypes"
	"BusinessProcess"            = "BusinessProcesses"
	"Task"                       = "Tasks"
	"ExchangePlan"               = "ExchangePlans"
	"DocumentJournal"            = "DocumentJournals"
	"Report"                     = "Reports"
	"DataProcessor"              = "DataProcessors"
	"CommonModule"               = "CommonModules"
	"ScheduledJob"               = "ScheduledJobs"
	"EventSubscription"          = "EventSubscriptions"
	"HTTPService"                = "HTTPServices"
	"WebService"                 = "WebServices"
	"DefinedType"                = "DefinedTypes"
	"Role"                       = "Roles"
	"Subsystem"                  = "Subsystems"
	"CommonForm"                 = "CommonForms"
	"CommonTemplate"             = "CommonTemplates"
	"CommonPicture"              = "CommonPictures"
	"CommonAttribute"            = "CommonAttributes"
	"SessionParameter"           = "SessionParameters"
	"FunctionalOption"           = "FunctionalOptions"
	"FunctionalOptionsParameter" = "FunctionalOptionsParameters"
	"Sequence"                   = "Sequences"
	"FilterCriterion"            = "FilterCriteria"
	"SettingsStorage"            = "SettingsStorages"
	"XDTOPackage"                = "XDTOPackages"
	"WSReference"                = "WSReferences"
	"StyleItem"                  = "StyleItems"
	"Language"                   = "Languages"
	"ExternalDataSource"         = "ExternalDataSources"
}

# --- Resolve paths ---

if (-not [System.IO.Path]::IsPathRooted($ConfigDir)) {
	$ConfigDir = Join-Path (Get-Location).ProviderPath $ConfigDir
}

if (-not (Test-Path $ConfigDir -PathType Container)) {
	Write-Host "[ERROR] Config directory not found: $ConfigDir"
	exit 1
}

# Длинная форма пути: Resolve-Path/параметр могут нести короткое имя 8.3 (NSHIRO~1), а
# перечисление файлов отдаёт длинное (nshirokov) — сравнение путей молча не совпадало.
$ConfigDir = (Get-Item -LiteralPath $ConfigDir -Force).FullName

$configXml = Join-Path $ConfigDir "Configuration.xml"
if (-not (Test-Path $configXml)) {
	Write-Host "[ERROR] Configuration.xml not found in: $ConfigDir"
	exit 1
}

# --- Support guard (Ext/ParentConfigurations.bin) ---
# See docs/1c-support-state-spec.md. Blocks edits of vendor objects "на замке" /
# read-only configs unless allowed. Trigger = bin present; reaction from
# .v8-project.json editingAllowedCheck (deny|warn|off, default deny). Never
# throws — guard errors degrade to allow.
function Get-RootUuid([string]$xmlPath) {
	if (-not (Test-Path $xmlPath)) { return $null }
	try {
		[xml]$mx = Get-Content -Path $xmlPath -Encoding UTF8
		$el = $mx.DocumentElement.FirstChild
		while ($el -and $el.NodeType -ne 'Element') { $el = $el.NextSibling }
		if ($el) { $u = $el.GetAttribute("uuid"); if ($u) { return $u } }
	} catch {}
	return $null
}
function Test-ExternalObjectRoot([string]$xmlPath) {
	if (-not (Test-Path $xmlPath)) { return $false }
	try {
		[xml]$mx = Get-Content -Path $xmlPath -Encoding UTF8
		$el = $mx.DocumentElement.FirstChild
		while ($el -and $el.NodeType -ne 'Element') { $el = $el.NextSibling }
		if ($el) { return @('ExternalDataProcessor','ExternalReport') -contains $el.LocalName }
	} catch {}
	return $false
}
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
function Get-EditMode([string]$cfgDir) {
	try {
		$pj = Find-V8Project (Get-Location).ProviderPath
		if (-not $pj) { $pj = Find-V8Project ([System.IO.Path]::GetFullPath($cfgDir)) }
		if (-not $pj) { return 'deny' }
		# UTF-8 явно: PS 5.1 читает файл без BOM как ANSI, и configSrc с кириллицей не совпал бы
		$proj = Get-Content -Raw -Encoding UTF8 $pj | ConvertFrom-Json
		# configSrc — от каталога .v8-project.json, а не от рабочего каталога: иначе из подкаталога
		# проекта база не сопоставляется и берётся правило проекта.
		$projDir = [System.IO.Path]::GetDirectoryName($pj)
		$cfgFull = [System.IO.Path]::GetFullPath($cfgDir).TrimEnd('\', '/')
		if ($proj.databases) {
			foreach ($db in $proj.databases) {
				if ($db.configSrc) {
					$src = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($projDir, $db.configSrc)).TrimEnd('\', '/')
					if ($cfgFull -eq $src -or $cfgFull.StartsWith($src + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
						if ($db.editingAllowedCheck) { return $db.editingAllowedCheck }
					}
				}
			}
		}
		if ($proj.editingAllowedCheck) { return $proj.editingAllowedCheck }
		return 'deny'
	} catch { return 'deny' }
}
function Assert-EditAllowed([string]$targetPath, [string]$require) {
	try {
		$rp = $targetPath
		try { $rp = (Resolve-Path $targetPath -ErrorAction Stop).ProviderPath } catch {}
		# Autonomous external object (EPF/ERF): never part of a config on support (issue #39).
		if (Test-ExternalObjectRoot $rp) { return }
		$elemUuid = Get-RootUuid $rp
		$cfgDir = $null; $binPath = $null
		$d = if (Test-Path $rp -PathType Container) { $rp } else { [System.IO.Path]::GetDirectoryName($rp) }
		for ($i = 0; $i -lt 12 -and $d; $i++) {
			if (Test-ExternalObjectRoot "$d.xml") { return }
			if (-not $elemUuid) { $elemUuid = Get-RootUuid "$d.xml" }
			if (-not $cfgDir) {
				$cand = Join-Path (Join-Path $d "Ext") "ParentConfigurations.bin"
				if ((Test-Path $cand) -or (Test-Path (Join-Path $d "Configuration.xml"))) { $cfgDir = $d; $binPath = $cand }
			}
			if ($elemUuid -and $cfgDir) { break }
			$parent = [System.IO.Path]::GetDirectoryName($d)
			if ($parent -eq $d) { break }
			$d = $parent
		}
		# New object (no element file): fall back to config root uuid.
		if (-not $elemUuid -and $cfgDir) { $elemUuid = Get-RootUuid (Join-Path $cfgDir "Configuration.xml") }
		if (-not $binPath -or -not (Test-Path $binPath)) { return }
		$bytes = [System.IO.File]::ReadAllBytes($binPath)
		if ($bytes.Length -le 32) { return }
		$start = 0
		if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { $start = 3 }
		$text = [System.Text.Encoding]::UTF8.GetString($bytes, $start, $bytes.Length - $start)
		$hm = [regex]::Match($text, '^\{6,(\d+),(\d+),')
		if (-not $hm.Success) { return }
		$G = [int]$hm.Groups[1].Value
		$K = [int]$hm.Groups[2].Value
		if ($K -eq 0) { return }
		$best = $null
		if ($elemUuid) {
			$u = [regex]::Escape($elemUuid.ToLower())
			foreach ($m in [regex]::Matches($text, "([0-2]),0,$u")) {
				$f1 = [int]$m.Groups[1].Value
				if ($null -eq $best -or $f1 -lt $best) { $best = $f1 }
			}
		}
		$blocked = $false; $code = ""; $reason = ""
		if ($G -eq 1) { $blocked = $true; $code = "capability-off"; $reason = "возможность изменения конфигурации выключена (вся конфигурация read-only)" }
		elseif ($require -eq 'removed') {
			if ($null -ne $best -and $best -ne 2) { $blocked = $true; $code = "not-removed"; $reason = "объект не снят с поддержки — удаление сломает обновления" }
		}
		else {
			if ($null -ne $best -and $best -eq 0) { $blocked = $true; $code = "locked"; $reason = "объект на замке — редактирование сломает обновления" }
		}
		if (-not $blocked) { return }
		$mode = Get-EditMode $cfgDir
		if ($mode -eq 'off') { return }
		# Use Console.Error (not Write-Error) — under ErrorActionPreference=Stop the
		# latter throws and would be swallowed by this function's own catch.
		if ($mode -eq 'warn') { [Console]::Error.WriteLine("[support-guard] ПРЕДУПРЕЖДЕНИЕ: $reason. Цель: $rp"); return }
		$head = "[support-guard] Редактирование отклонено: это объект типовой конфигурации на поддержке поставщика, прямое редактирование молча сломает будущие обновления."
		$cfe = "Рекомендуемый путь: внести доработку в расширение (навыки cfe-borrow / cfe-patch-method) — состояние поддержки менять не нужно, обновления вендора сохраняются."
		$offNote = "Снять проверку для этой базы: editingAllowedCheck = warn|off в .v8-project.json."
		if ($code -eq "capability-off") {
			$state = "Состояние: у всей конфигурации выключена возможность изменения (режим read-only «из коробки») — поэтому объект «$rp» редактировать нельзя."
			$fix = "Либо снять защиту явно (навык support-edit, два шага):`n  1. support-edit -Path ""$cfgDir"" -Capability on — включить возможность изменения (объекты пока остаются на замке);`n  2. support-edit -Path ""$rp"" -Set editable — открыть этот объект для редактирования.`n  Изменение применяется в базу полной загрузкой выгрузки и обходит механизм обновлений вендора."
		} elseif ($code -eq "not-removed") {
			$state = "Состояние: объект «$rp» на поддержке (не снят с поддержки) — его удаление разорвёт обновления вендора."
			$fix = "Либо сначала снять объект с поддержки, затем удалять:`n  support-edit -Path ""$rp"" -Set off-support — объект уходит из-под обновлений, после этого удаление безопасно."
		} else {
			$state = "Состояние: объект «$rp» на замке (возможность изменения конфигурации включена, но сам объект не редактируется)."
			$fix = "Либо разрешить редактирование этого объекта (навык support-edit, выбрать одно):`n  support-edit -Path ""$rp"" -Set editable — редактировать и дальше получать обновления вендора (возможны конфликты слияния);`n  support-edit -Path ""$rp"" -Set off-support — снять с поддержки: обновления по объекту больше не приходят."
		}
		[Console]::Error.WriteLine("$head`n$state`n$cfe`n$fix`n$offNote")
		exit 1
	} catch { return }
}

# --- Parse object spec ---

# Таблица внешнего источника — единственный объект с четырёхчастным именем: она лежит не в
# каталоге вида, а внутри источника, и числится в ChildObjects файла источника, не конфигурации.
$edsSource = ""
if ($Object -match '^ExternalDataSource\.([^.]+)\.Table\.(.+)$') {
	$edsSource = $Matches[1]
	$objType = "Table"
	$objName = $Matches[2]
} else {
	$parts = $Object -split "\.", 2
	if ($parts.Count -ne 2 -or -not $parts[0] -or -not $parts[1]) {
		Write-Host "[ERROR] Invalid object format '$Object'. Expected: Type.Name (e.g. Catalog.Товары) or ExternalDataSource.Источник.Table.Таблица"
		exit 1
	}
	$objType = $parts[0]
	$objName = $parts[1]
}

if ($edsSource) {
	$typePlural = Join-Path (Join-Path "ExternalDataSources" $edsSource) "Tables"
} else {
	if (-not $typePluralMap.ContainsKey($objType)) {
		Write-Host "[ERROR] Unknown type '$objType'. Supported: $($typePluralMap.Keys -join ', ')"
		exit 1
	}
	$typePlural = $typePluralMap[$objType]
}

# Реестр, где объект числится: обычно ChildObjects конфигурации, а для таблицы — файл источника.
if ($edsSource) {
	$registryXml = Join-Path (Join-Path $ConfigDir "ExternalDataSources") "$edsSource.xml"
	$registryRoot = "ExternalDataSource"
	$registryLabel = "ExternalDataSources/$edsSource.xml"
	if (-not (Test-Path $registryXml)) {
		Write-Host "[ERROR] External data source '$edsSource' not found: $registryLabel"
		exit 1
	}
} else {
	$registryXml = $configXml
	$registryRoot = "Configuration"
	$registryLabel = "Configuration.xml"
}

Write-Host "=== meta-remove: ${objType}.${objName} ==="
Write-Host ""

if ($DryRun) {
	Write-Host "[DRY-RUN] No changes will be made"
	Write-Host ""
}

$actions = 0
$errors = 0

# Копия из form-remove: одна задача — одна реализация, расходиться им нельзя.
function Remove-NodeWithIndent {
	param([System.Xml.XmlNode]$node)
	$parent = $node.ParentNode
	if (-not $parent) { return }
	$prev = $node.PreviousSibling
	if ($prev -and $prev.NodeType -eq [System.Xml.XmlNodeType]::Whitespace) {
		$parent.RemoveChild($prev) | Out-Null
	}
	$parent.RemoveChild($node) | Out-Null
	# Опустевший контейнер: остаётся отступ-whitespace, и XmlWriter пишет пару
	# <ChildObjects>\n\t\t</ChildObjects>. Платформа пишет только <ChildObjects/>.
	if ($parent.SelectNodes("*").Count -eq 0) { $parent.IsEmpty = $true }
}

function Save-XmlPreservingStyle {
	param([System.Xml.XmlDocument]$doc, [string]$path)

	$encBom = New-Object System.Text.UTF8Encoding($true)
	$settings = New-Object System.Xml.XmlWriterSettings
	$settings.Encoding = $encBom
	$settings.Indent = $false
	$settings.NewLineHandling = [System.Xml.NewLineHandling]::None

	# Через MemoryStream, а не прямо в файл: нужен шаг пост-обработки строки.
	$memStream = New-Object System.IO.MemoryStream
	$writer = [System.Xml.XmlWriter]::Create($memStream, $settings)
	$doc.Save($writer)
	$writer.Flush(); $writer.Close()

	$xmlText = [System.Text.Encoding]::UTF8.GetString($memStream.ToArray())
	$memStream.Close()
	if ($xmlText.Length -gt 0 -and $xmlText[0] -eq [char]0xFEFF) { $xmlText = $xmlText.Substring(1) }
	$xmlText = $xmlText.Replace('encoding="utf-8"', 'encoding="UTF-8"')
	# Пустой элемент: XmlWriter отдаёт `<a />`, Конфигуратор пишет `<a/>`. Внутри
	# CDATA/комментария ` />` может быть содержимым (там `>` не экранируется),
	# поэтому они идут первыми ветками альтернации и возвращаются как есть.
	$xmlText = [regex]::Replace($xmlText, '(?s)<!\[CDATA\[.*?\]\]>|<!--.*?-->|(?<=\S) />', { param($m) if ($m.Value -eq ' />') { '/>' } else { $m.Value } })
	# Целевой перевод строки: стиль файла-назначения — правка наследует его (#44/#46/#47),
	# новый файл получает канон выгрузки CRLF. Зеркало _detect_xml_style в py-порту.
	$targetEol = if ((Test-Path -LiteralPath $path) -and ([System.IO.File]::ReadAllText($path) -notmatch "`r`n")) { "`n" } else { "`r`n" }
	$xmlText = ($xmlText -replace "`r`n", "`n") -replace "`n", $targetEol
	[System.IO.File]::WriteAllText($path, $xmlText, $encBom)
}

# --- План: подсистемы (сбор без изменений) ---

function Find-SubsystemHits {
	param([string]$dir)

	$hits = @()
	$xmlFiles = @(Get-ChildItem $dir -Filter "*.xml" -File -ErrorAction SilentlyContinue)
	foreach ($xmlFile in $xmlFiles) {
		$ssDoc = New-Object System.Xml.XmlDocument
		$ssDoc.PreserveWhitespace = $true
		try { $ssDoc.Load($xmlFile.FullName) } catch { continue }

		$ssNs = New-Object System.Xml.XmlNamespaceManager($ssDoc.NameTable)
		$ssNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
		$ssNs.AddNamespace("v8", "http://v8.1c.ru/8.1/data/core")

		$ssNode = $ssDoc.DocumentElement.SelectSingleNode("md:Subsystem", $ssNs)
		if (-not $ssNode) { continue }
		$propsNode = $ssNode.SelectSingleNode("md:Properties", $ssNs)
		if (-not $propsNode) { continue }
		$contentNode = $propsNode.SelectSingleNode("md:Content", $ssNs)
		if (-not $contentNode) { continue }
		$ssNameNode = $propsNode.SelectSingleNode("md:Name", $ssNs)
		$ssName = if ($ssNameNode) { $ssNameNode.InnerText } else { $xmlFile.BaseName }

		$targetRef = "${objType}.${objName}"
		$foundInFile = $false
		foreach ($item in @($contentNode.ChildNodes)) {
			if ($item.NodeType -ne 'Element') { continue }
			if ($item.InnerText.Trim() -eq $targetRef) { $foundInFile = $true; break }
		}
		if ($foundInFile) {
			$hits += @{ Path = $xmlFile.FullName; Rel = $xmlFile.FullName.Substring($ConfigDir.Length + 1); Name = $ssName }
		}

		$childDir = Join-Path $dir ($xmlFile.BaseName)
		$childSubsystems = Join-Path $childDir "Subsystems"
		if (Test-Path $childSubsystems -PathType Container) {
			$hits += @(Find-SubsystemHits -dir $childSubsystems)
		}
	}
	return $hits
}

function Get-ObjectFileRelPaths {
	param([string]$dir)
	if (-not (Test-Path -LiteralPath $dir)) { return @() }
	return @(Get-ChildItem -LiteralPath $dir -Recurse -File | Sort-Object FullName | ForEach-Object {
		$_.FullName.Substring($ConfigDir.Length + 1)
	})
}

# --- 1. Find object files ---

$typeDir = Join-Path $ConfigDir $typePlural
$objXml = Join-Path $typeDir "$objName.xml"
$objDir = Join-Path $typeDir $objName

# Support guard — removal requires the object be снят-с-поддержки (f1=2).
Assert-EditAllowed $objXml 'removed'

$hasXml = Test-Path $objXml
$hasDir = Test-Path $objDir -PathType Container

if (-not $hasXml -and -not $hasDir) {
	# Check if registered in Configuration.xml before proceeding
	$cfgCheckDoc = New-Object System.Xml.XmlDocument
	$cfgCheckDoc.PreserveWhitespace = $true
	$cfgCheckDoc.Load($registryXml)
	$cfgCheckNs = New-Object System.Xml.XmlNamespaceManager($cfgCheckDoc.NameTable)
	$cfgCheckNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
	$cfgCheckNode = $cfgCheckDoc.DocumentElement.SelectSingleNode("md:$registryRoot/md:ChildObjects", $cfgCheckNs)
	$registeredInCfg = $false
	if ($cfgCheckNode) {
		foreach ($child in @($cfgCheckNode.ChildNodes)) {
			if ($child.NodeType -ne 'Element') { continue }
			if ($child.LocalName -eq $objType -and $child.InnerText.Trim() -eq $objName) {
				$registeredInCfg = $true; break
			}
		}
	}
	if (-not $registeredInCfg) {
		Write-Host "[ERROR] Object not found: $typePlural/$objName.xml and not registered in $registryLabel"
		exit 1
	}
	Write-Host "[WARN]  Object files not found: $typePlural/$objName.xml"
	Write-Host "        Proceeding with deregistration only..."
} else {
	if ($hasXml) { Write-Host "[FOUND] $typePlural/$objName.xml" }
	if ($hasDir) {
		$fileCount = @(Get-ChildItem $objDir -Recurse -File).Count
		Write-Host "[FOUND] $typePlural/$objName/ ($fileCount files)"
	}
}

# --- 2. Reference check ---

# Build search patterns based on object type

# Type → reference type name (used in XML <v8:Type> elements)
$typeRefNames = @{
	"Catalog"                    = @("CatalogRef","CatalogObject")
	"Document"                   = @("DocumentRef","DocumentObject")
	"Enum"                       = @("EnumRef")
	"ExchangePlan"               = @("ExchangePlanRef","ExchangePlanObject")
	"ChartOfAccounts"            = @("ChartOfAccountsRef","ChartOfAccountsObject")
	"ChartOfCharacteristicTypes" = @("ChartOfCharacteristicTypesRef","ChartOfCharacteristicTypesObject")
	"ChartOfCalculationTypes"    = @("ChartOfCalculationTypesRef","ChartOfCalculationTypesObject")
	"BusinessProcess"            = @("BusinessProcessRef","BusinessProcessObject")
	"Task"                       = @("TaskRef","TaskObject")
}

# Type → Russian manager name (used in BSL code: Справочники.Товары)
$typeRuManager = @{
	"Catalog"                    = "Справочники"
	"Document"                   = "Документы"
	"Enum"                       = "Перечисления"
	"Constant"                   = "Константы"
	"InformationRegister"        = "РегистрыСведений"
	"AccumulationRegister"       = "РегистрыНакопления"
	"AccountingRegister"         = "РегистрыБухгалтерии"
	"CalculationRegister"        = "РегистрыРасчета"
	"ChartOfAccounts"            = "ПланыСчетов"
	"ChartOfCharacteristicTypes" = "ПланыВидовХарактеристик"
	"ChartOfCalculationTypes"    = "ПланыВидовРасчета"
	"BusinessProcess"            = "БизнесПроцессы"
	"Task"                       = "Задачи"
	"ExchangePlan"               = "ПланыОбмена"
	"Report"                     = "Отчеты"
	"DataProcessor"              = "Обработки"
	"DocumentJournal"            = "ЖурналыДокументов"
	"CommonModule"               = $null
}

$searchPatterns = @()

# 1) XML type references: CatalogRef.Name, CatalogObject.Name
if ($typeRefNames.ContainsKey($objType)) {
	foreach ($refName in $typeRefNames[$objType]) {
		$searchPatterns += "$refName.$objName"
	}
}

# 2) BSL code references: Справочники.Name, Catalogs.Name
$ruMgr = $typeRuManager[$objType]
if ($ruMgr) {
	$searchPatterns += "$ruMgr.$objName"
}
# English manager = plural directory name
$searchPatterns += "$typePlural.$objName"

# 2а) Внешний источник данных: ссылки на сам источник и на его таблицы
if ($objType -eq "ExternalDataSource") {
	$searchPatterns += "ExternalDataSource.$objName."
	$searchPatterns += "ВнешниеИсточникиДанных.$objName"
	$searchPatterns += "ExternalDataSources.$objName"
}
if ($edsSource) {
	$searchPatterns += "ExternalDataSource.$edsSource.Table.$objName"
	$searchPatterns += "ExternalDataSourceTableRef.$edsSource.$objName"
	$searchPatterns += "ВнешниеИсточникиДанных.$edsSource.Таблицы.$objName"
}

# 3) CommonModule: method calls in BSL (ModuleName.)
if ($objType -eq "CommonModule") {
	$searchPatterns += "$objName."
}

# 4) ScheduledJob/EventSubscription handler references
if ($objType -eq "CommonModule") {
	$searchPatterns += "<Handler>$objName."
	$searchPatterns += "<MethodName>$objName."
}

# Exclude object's own files from search
$excludeDirs = @()
if ($hasDir) { $excludeDirs += $objDir }
$excludeFile = ""
if ($hasXml) { $excludeFile = $objXml }

# Ссылки на формы удаляемого объекта: слоты вида <DefaultListForm>, <ChoiceForm>,
# <SettingsStorage>, элемент начальной страницы. Их, в отличие от типов и вызовов в .bsl,
# можно починить однозначно — пустой слот легален, — поэтому -Force их чистит.
$formSlotRe = [regex]("<([A-Za-z0-9_.]+)>(" + [regex]::Escape("${objType}.${objName}") + "\.Form\.[^<]+|" + [regex]::Escape("CommonForm.${objName}") + ")</")
$formSlotFiles = @{}
$formSlotTags = @{}

# Search all XML and BSL files
$references = @()
$searchExtensions = @(".xml", ".bsl")

# EnumerateFiles одним проходом, а не Get-ChildItem -Recurse дважды: на ERP (73 904 XML)
# обход обёртками занимает 180 с против 47 с, а проходов было два.
$typeNameRef = "${objType}.${objName}"
foreach ($filePath in [System.IO.Directory]::EnumerateFiles($ConfigDir, "*.*", [System.IO.SearchOption]::AllDirectories)) {
	$ext = [System.IO.Path]::GetExtension($filePath).ToLowerInvariant()
	if ($searchExtensions -notcontains $ext) { continue }

	# Skip own files
	if ($excludeFile -and $filePath -eq $excludeFile) { continue }
	if ($excludeDirs.Count -gt 0) {
		$skip = $false
		foreach ($ed in $excludeDirs) {
			if ($filePath -eq $ed -or $filePath.StartsWith($ed.TrimEnd([System.IO.Path]::DirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) { $skip = $true; break }
		}
		if ($skip) { continue }
	}

	$relPath = $filePath.Substring($ConfigDir.Length + 1)
	# Auto-cleaned: ChildObjects в Configuration.xml и состав подсистем. Сам Configuration.xml
	# при этом НЕ слепая зона — его form-слоты (DefaultReportForm и соседи) не чистятся
	# автоматически и раньше терялись молча.
	$isConfigXml = ($relPath -eq "Configuration.xml")
	$isAutoCleaned = $isConfigXml -or ($relPath -eq "ConfigDumpInfo.xml") -or $relPath.StartsWith("Subsystems")

	$content = [System.IO.File]::ReadAllText($filePath, [System.Text.Encoding]::UTF8)

	if ($ext -eq ".xml") {
		$slotMatches = $formSlotRe.Matches($content)
		if ($slotMatches.Count -gt 0) {
			$formSlotFiles[$filePath] = $relPath
			if (-not $formSlotTags.ContainsKey($filePath)) { $formSlotTags[$filePath] = @() }
			foreach ($m in $slotMatches) {
				$formSlotTags[$filePath] += $m.Groups[1].Value
				$references += @{ File = $relPath; Pattern = "<$($m.Groups[1].Value)>$($m.Groups[2].Value)"; FormSlot = $true }
			}
		}
	}

	if ($isAutoCleaned) { continue }

	# Общие паттерны ищем в тексте БЕЗ form-слотов: «Catalog.Товары» есть внутри
	# «Catalog.Товары.Form.X», и файл со слотом попадал бы в список дважды. Вырезаем слоты,
	# а не пропускаем файл целиком — иначе настоящая ссылка рядом со слотом осталась бы
	# незамеченной, а её, в отличие от слота, автоматически не починить.
	$contentNoSlots = if ($formSlotFiles.ContainsKey($filePath)) { $formSlotRe.Replace($content, "") } else { $content }

	$matched = $false
	foreach ($pat in $searchPatterns) {
		if ($contentNoSlots.Contains($pat)) {
			$references += @{ File = $relPath; Pattern = $pat }
			$matched = $true
			break  # one match per file is enough
		}
	}
	if ($ext -eq ".xml" -and -not $matched -and $contentNoSlots.Contains($typeNameRef)) {
		$references += @{ File = $relPath; Pattern = $typeNameRef }
	}
}

# --- План удаления (печатается до любых изменений) ---

$objectFiles = if ($hasDir) { @(Get-ObjectFileRelPaths $objDir) } else { @() }
$hasObjRegistration = $false
$planRegDoc = New-Object System.Xml.XmlDocument
$planRegDoc.PreserveWhitespace = $true
try {
	$planRegDoc.Load($registryXml)
	$planRegNs = New-Object System.Xml.XmlNamespaceManager($planRegDoc.NameTable)
	$planRegNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
	$planChildren = $planRegDoc.DocumentElement.SelectSingleNode("md:$registryRoot/md:ChildObjects", $planRegNs)
	if ($planChildren) {
		foreach ($child in @($planChildren.ChildNodes)) {
			if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $objType -and $child.InnerText.Trim() -eq $objName) {
				$hasObjRegistration = $true; break
			}
		}
	}
} catch { }

$subsystemsDir = Join-Path $ConfigDir "Subsystems"
$subsystemHits = @()
if (Test-Path $subsystemsDir -PathType Container) {
	$subsystemHits = @(Find-SubsystemHits -dir $subsystemsDir)
}

Write-Host ""
Write-Host "--- Plan ---"
if (-not $KeepFiles) {
	if ($hasDir) {
		Write-Host "Delete directory: $typePlural/$objName/ ($($objectFiles.Count) file(s))"
		foreach ($relFile in $objectFiles) { Write-Host "  $relFile" }
	}
	if ($hasXml) { Write-Host "Delete file: $typePlural/$objName.xml" }
	if (-not $hasDir -and -not $hasXml) { Write-Host "Delete files: none" }
} else {
	Write-Host "Keep files (-KeepFiles): $typePlural/$objName/ ($($objectFiles.Count) file(s)), $typePlural/$objName.xml"
	foreach ($relFile in $objectFiles) { Write-Host "  $relFile" }
}
Write-Host "Modify ${registryLabel}:"
if ($hasObjRegistration) {
	Write-Host "  - remove <$objType>$objName</$objType> from ChildObjects"
} else {
	Write-Host "  - registration not found in ChildObjects"
}
if ($subsystemHits.Count -gt 0) {
	Write-Host "Modify Subsystems:"
	foreach ($hit in ($subsystemHits | Sort-Object { $_.Rel }, { $_.Name })) {
		Write-Host "  - $($hit.Rel): remove from subsystem '$($hit.Name)'"
	}
}
if ($formSlotFiles.Count -gt 0) {
	Write-Host "Modify form slots (only with -Force):"
	foreach ($slotPath in ($formSlotFiles.Keys | Sort-Object)) {
		$tags = @($formSlotTags[$slotPath] | Sort-Object -Unique)
		Write-Host "  - $($formSlotFiles[$slotPath]): $($tags -join ', ')"
	}
}

# --- Ссылки и гейт ---

Write-Host ""
Write-Host "--- References ---"
$clearableRefs = @($references | Where-Object { $_.FormSlot })
$unresolvedRefs = @($references | Where-Object { -not $_.FormSlot })
$clearableFiles = @($clearableRefs | ForEach-Object { $_.File } | Sort-Object -Unique)
$unresolvedFiles = @($unresolvedRefs | ForEach-Object { $_.File } | Sort-Object -Unique)
if ($references.Count -gt 0) {
	Write-Host "[WARN]  Found $($references.Count) reference(s) to ${objType}.${objName}:"
	$groupedRefs = $references | Group-Object { "$($_.File)|$($_.Pattern)|$($_.FormSlot)" } | Sort-Object Name
	foreach ($grp in $groupedRefs) {
		$parts = $grp.Name.Split("|")
		$cls = if ($parts[2] -eq "True") { "[clearable]" } else { "[unresolved]" }
		$suffix = if ($grp.Count -gt 1) { " x$($grp.Count)" } else { "" }
		if ($cls -eq "[clearable]") {
			Write-Host "  $cls $($parts[0]) — $($parts[1])$suffix"
		} else {
			Write-Host "  $cls $($parts[0]) — pattern: $($parts[1])$suffix"
		}
	}
	Write-Host ""

	if (-not $Force -and -not $DryRun) {
		Write-Host "[BLOCKED] Removal stopped: $($references.Count) reference(s) found. No changes made."
		if ($clearableRefs.Count -gt 0) {
			Write-Host "-Force would clear $($clearableRefs.Count) form slot reference(s) in: $($clearableFiles -join ', ')"
		}
		if ($unresolvedRefs.Count -gt 0) {
			Write-Host "-Force would NOT fix $($unresolvedRefs.Count) reference(s) (types/BSL/other); they would remain broken in: $($unresolvedFiles -join ', ')"
		}
		Write-Host "Rerun with -Force only after the user confirms this plan,"
		Write-Host "or if the user already approved it in this task."
		exit 1
	}
	if ($Force -and -not $DryRun) {
		Write-Host "[WARN]  -Force: proceeding despite $($references.Count) reference(s)"
		if ($clearableRefs.Count -gt 0) {
			Write-Host "        will clear $($clearableRefs.Count) form slot reference(s) in: $($clearableFiles -join ', ')"
		}
		if ($unresolvedRefs.Count -gt 0) {
			Write-Host "        will NOT fix $($unresolvedRefs.Count) reference(s); they will remain broken in: $($unresolvedFiles -join ', ')"
		}
	} elseif ($DryRun) {
		if ($Force) {
			Write-Host "[DRY-RUN] With -Force: would proceed despite $($references.Count) reference(s)"
			if ($clearableRefs.Count -gt 0) {
				Write-Host "        would clear $($clearableRefs.Count) form slot reference(s) in: $($clearableFiles -join ', ')"
			}
			if ($unresolvedRefs.Count -gt 0) {
				Write-Host "        would NOT fix $($unresolvedRefs.Count) reference(s); they would remain broken in: $($unresolvedFiles -join ', ')"
			}
		} else {
			Write-Host "[DRY-RUN] Without -Force, removal would be blocked by $($references.Count) reference(s)."
			if ($clearableRefs.Count -gt 0 -or $unresolvedRefs.Count -gt 0) {
				Write-Host "[DRY-RUN] With -Force: clearable form slots would be cleared; unresolved references would remain broken."
			}
		}
	}
} else {
	Write-Host "[OK]    No references found"
}

# --- 3. Remove from registry ChildObjects (Configuration.xml или файл внешнего источника) ---

Write-Host ""
Write-Host "--- $registryLabel ---"

$xmlDoc = New-Object System.Xml.XmlDocument
$xmlDoc.PreserveWhitespace = $true
$xmlDoc.Load($registryXml)

$ns = New-Object System.Xml.XmlNamespaceManager($xmlDoc.NameTable)
$ns.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
$ns.AddNamespace("v8", "http://v8.1c.ru/8.1/data/core")

$cfgNode = $xmlDoc.DocumentElement.SelectSingleNode("md:$registryRoot", $ns)
if (-not $cfgNode) {
	Write-Host "[ERROR] $registryRoot element not found in $registryLabel"
	$errors++
} else {
	$childObjects = $cfgNode.SelectSingleNode("md:ChildObjects", $ns)
	if ($childObjects) {
		$found = $false
		foreach ($child in @($childObjects.ChildNodes)) {
			if ($child.NodeType -ne 'Element') { continue }
			if ($child.LocalName -eq $objType -and $child.InnerText.Trim() -eq $objName) {
				$found = $true
				if (-not $DryRun) {
					# Remove preceding whitespace if present
					$prev = $child.PreviousSibling
					if ($prev -and $prev.NodeType -eq 'Whitespace') {
						$childObjects.RemoveChild($prev) | Out-Null
					}
					$childObjects.RemoveChild($child) | Out-Null
				}
				if ($DryRun) {
					Write-Host "[DRY]   Would remove <$objType>$objName</$objType> from ChildObjects"
				} else {
					Write-Host "[OK]    Removed <$objType>$objName</$objType> from ChildObjects"
				}
				$actions++
				break
			}
		}
		if (-not $found) {
			Write-Host "[WARN]  <$objType>$objName</$objType> not found in ChildObjects"
		}
	}

	# Save Configuration.xml
	if ($actions -gt 0 -and -not $DryRun) {
		$enc = New-Object System.Text.UTF8Encoding $true
		# Через MemoryStream, а не прямо в файл: нужен шаг пост-обработки строки.
		$settings = New-Object System.Xml.XmlWriterSettings
		$settings.Encoding = $enc
		$settings.Indent = $false
		$settings.NewLineHandling = [System.Xml.NewLineHandling]::None
		$memStream = New-Object System.IO.MemoryStream
		$writer = [System.Xml.XmlWriter]::Create($memStream, $settings)
		$xmlDoc.Save($writer)
		$writer.Flush(); $writer.Close()

		$xmlText = [System.Text.Encoding]::UTF8.GetString($memStream.ToArray())
		$memStream.Close()
		if ($xmlText.Length -gt 0 -and $xmlText[0] -eq [char]0xFEFF) { $xmlText = $xmlText.Substring(1) }
		$xmlText = $xmlText.Replace('encoding="utf-8"', 'encoding="UTF-8"')
		# Пустой элемент: XmlWriter отдаёт `<a />`, Конфигуратор пишет `<a/>`. Внутри
		# CDATA/комментария ` />` может быть содержимым (там `>` не экранируется),
		# поэтому они идут первыми ветками альтернации и возвращаются как есть.
		$xmlText = [regex]::Replace($xmlText, '(?s)<!\[CDATA\[.*?\]\]>|<!--.*?-->|(?<=\S) />', { param($m) if ($m.Value -eq ' />') { '/>' } else { $m.Value } })
		# Целевой перевод строки: стиль файла-назначения — правка наследует его (#44/#46/#47),
		# новый файл получает канон выгрузки CRLF. Зеркало _detect_xml_style в py-порту.
		$targetEol = if ((Test-Path -LiteralPath $registryXml) -and ([System.IO.File]::ReadAllText($registryXml) -notmatch "`r`n")) { "`n" } else { "`r`n" }
		$xmlText = ($xmlText -replace "`r`n", "`n") -replace "`n", $targetEol
		[System.IO.File]::WriteAllText($registryXml, $xmlText, $enc)
		Write-Host "[OK]    $registryLabel saved"
	}
}

# --- 4. Remove from subsystem Content ---

Write-Host ""
Write-Host "--- Subsystems ---"

$subsystemsCleaned = 0
if (-not (Test-Path $subsystemsDir -PathType Container)) {
	Write-Host "[OK]    No Subsystems directory"
} elseif ($subsystemHits.Count -eq 0) {
	Write-Host "[OK]    Not referenced in any subsystem"
} else {
	$targetRef = "${objType}.${objName}"
	foreach ($hitGrp in ($subsystemHits | Group-Object { $_.Path } | Sort-Object Name)) {
		$hitPath = $hitGrp.Name
		$hitRel = ($hitGrp.Group | Select-Object -First 1).Rel
		if ($DryRun) {
			foreach ($hit in $hitGrp.Group) {
				Write-Host "[DRY]   Would remove from subsystem '$($hit.Name)' in $hitRel"
			}
			$subsystemsCleaned += $hitGrp.Group.Count
			continue
		}
		$ssDoc = New-Object System.Xml.XmlDocument
		$ssDoc.PreserveWhitespace = $true
		try { $ssDoc.Load($hitPath) } catch { continue }
		$ssNs = New-Object System.Xml.XmlNamespaceManager($ssDoc.NameTable)
		$ssNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
		$ssNs.AddNamespace("v8", "http://v8.1c.ru/8.1/data/core")
		$ssNode = $ssDoc.DocumentElement.SelectSingleNode("md:Subsystem", $ssNs)
		if (-not $ssNode) { continue }
		$contentNode = $ssNode.SelectSingleNode("md:Properties/md:Content", $ssNs)
		if (-not $contentNode) { continue }
		$modified = $false
		foreach ($item in @($contentNode.ChildNodes)) {
			if ($item.NodeType -ne 'Element') { continue }
			if ($item.InnerText.Trim() -eq $targetRef) {
				$prev = $item.PreviousSibling
				if ($prev -and $prev.NodeType -eq 'Whitespace') {
					$contentNode.RemoveChild($prev) | Out-Null
				}
				$contentNode.RemoveChild($item) | Out-Null
				$modified = $true
				$subsystemsCleaned++
				foreach ($hit in $hitGrp.Group) {
					Write-Host "[OK]    Removed from subsystem '$($hit.Name)' in $hitRel"
				}
			}
		}
		if ($modified) {
			Save-XmlPreservingStyle $ssDoc $hitPath
		}
	}
}

# --- 4b. Clear form slots pointing at this object's forms ---

# Только слоты форм: пустой слот легален (164 508 пустых на корпус), поэтому замена
# однозначна. Ссылки на типы и вызовы в .bsl не трогаем — чем их заменить, неизвестно.
if ($formSlotFiles.Count -gt 0) {
	Write-Host ""
	Write-Host "--- Form slots ---"
	foreach ($slotPath in ($formSlotFiles.Keys | Sort-Object)) {
		$slotTags = @($formSlotTags[$slotPath] | Sort-Object -Unique)
		if ($DryRun) {
			$dryPrefix = if ($Force) { "[DRY]   Would clear form slot(s)" } else { "[DRY]   With -Force would clear form slot(s)" }
			Write-Host "$dryPrefix in $($formSlotFiles[$slotPath]): $($slotTags -join ', ')"
			continue
		}
		$slotDoc = New-Object System.Xml.XmlDocument
		$slotDoc.PreserveWhitespace = $true
		$slotDoc.Load($slotPath)
		$isFormFile = $slotDoc.DocumentElement -and $slotDoc.DocumentElement.LocalName -eq "Form"
		$touched = @()
		foreach ($node in @($slotDoc.SelectNodes("//*"))) {
			if ($node.NodeType -ne [System.Xml.XmlNodeType]::Element) { continue }
			if ($node.SelectNodes("*").Count -gt 0) { continue }
			$val = $node.InnerText.Trim()
			if (-not $val) { continue }
			# Сравнение регистронезависимое — как у платформы (в py-порту .lower()).
			if ($val -ne "CommonForm.$objName" -and -not $val.StartsWith("${objType}.${objName}.Form.")) { continue }

			$parent = $node.ParentNode
			if ($node.LocalName -eq "Form" -and $parent -and $parent.LocalName -eq "Item") {
				$touched += "$($parent.LocalName)/$($node.LocalName)"
				Remove-NodeWithIndent $parent
			} elseif ($isFormFile) {
				# Внутри Ext/Form.xml пустых <ChoiceForm/> и <SettingsStorage/> нет ни одного —
				# каноничное «не задано» там это отсутствие тега.
				$touched += $node.LocalName
				Remove-NodeWithIndent $node
			} else {
				# IsEmpty, а не InnerText="": Конфигуратор пустых пар не пишет.
				$touched += $node.LocalName
				$node.IsEmpty = $true
			}
		}
		if ($touched.Count -eq 0) { continue }
		Save-XmlPreservingStyle $slotDoc $slotPath
		Write-Host "[OK]    Cleared in $($formSlotFiles[$slotPath]): $(($touched | Sort-Object -Unique) -join ', ')"
	}
}

if ($unresolvedRefs.Count -gt 0 -and $Force -and -not $DryRun) {
	Write-Host ""
	Write-Host "[WARN]  Unresolved reference(s) were NOT modified and remain broken:"
	foreach ($grp in ($unresolvedRefs | Group-Object { "$($_.File)|$($_.Pattern)" } | Sort-Object Name)) {
		$parts = $grp.Name.Split("|")
		Write-Host "        $($parts[0]) — pattern: $($parts[1])"
	}
}

# --- 5. Delete object files ---

Write-Host ""
Write-Host "--- Files ---"

if (-not $KeepFiles) {
	if ($hasDir -and -not $DryRun) {
		Remove-Item $objDir -Recurse -Force
		Write-Host "[OK]    Deleted directory: $typePlural/$objName/"
		$actions++
	} elseif ($hasDir) {
		Write-Host "[DRY]   Would delete directory: $typePlural/$objName/"
		$actions++
	}

	if ($hasXml -and -not $DryRun) {
		Remove-Item $objXml -Force
		Write-Host "[OK]    Deleted file: $typePlural/$objName.xml"
		$actions++
	} elseif ($hasXml) {
		Write-Host "[DRY]   Would delete file: $typePlural/$objName.xml"
		$actions++
	}

	if (-not $hasXml -and -not $hasDir) {
		Write-Host "[OK]    No files to delete"
	}
} else {
	Write-Host "[SKIP]  File deletion skipped (-KeepFiles)"
}

# --- Summary ---

Write-Host ""
$totalActions = $actions + $subsystemsCleaned
if ($DryRun) {
	Write-Host "=== Dry run complete: $totalActions actions would be performed ==="
} else {
	Write-Host "=== Done: $totalActions actions performed ($subsystemsCleaned subsystem references removed) ==="
}

if ($errors -gt 0) {
	exit 1
}
exit 0
