# meta-edit v1.79 — Edit existing 1C metadata object XML
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
[CmdletBinding(PositionalBinding=$false)]
param(
	[string]$DefinitionFile,

	[Parameter(Mandatory)]
	[Alias('Path')]
	[string]$ObjectPath,

	# Inline mode (alternative to DefinitionFile)
	[ValidateSet(
		"add-attribute", "add-ts", "add-dimension", "add-resource",
		"add-enumValue", "add-column", "add-form", "add-template", "add-command",
		"add-owner", "add-registerRecord", "add-basedOn", "add-inputByString",
		"add-dataLockField", "add-registeredDocument", "add-predefined",
		"remove-attribute", "remove-ts", "remove-dimension", "remove-resource",
		"remove-enumValue", "remove-column", "remove-form", "remove-template", "remove-command",
		"remove-owner", "remove-registerRecord", "remove-basedOn", "remove-inputByString",
		"remove-dataLockField", "remove-registeredDocument",
		"add-ts-attribute", "remove-ts-attribute", "modify-ts-attribute", "modify-ts",
		"modify-attribute", "modify-dimension", "modify-resource",
		"modify-enumValue", "modify-column",
		"modify-property",
		"set-owners", "set-registerRecords", "set-basedOn", "set-inputByString",
		"set-dataLockFields", "set-registeredDocuments"
	)]
	[string]$Operation,
	[string]$Value,

	[switch]$NoValidate
)

$ErrorActionPreference = "Stop"

# --- Булевы флаги DSL: прощающий ввод ---
# Флаг строкой или числом — однозначная ошибка автора JSON: true|да|истина|1 / false|нет|ложь|0 (без
# регистра; 1/0 — и числом) приводим к bool молча. Иное — ошибка без записи: молчаливое «false» из «yes»
# хуже отказа. Без общего читателя порты расходились: PS (-eq) принимал "false", py (is) — нет.
function ConvertTo-DslBool {
	param($Value, [string]$Key, [bool]$Default)
	if ($null -eq $Value) { return $Default }
	if ($Value -is [bool]) { return $Value }
	if ($Value -is [string]) {
		$t = $Value.Trim().ToLowerInvariant()
		if (@('true', 'да', 'истина', '1') -ccontains $t) { return $true }
		if (@('false', 'нет', 'ложь', '0') -ccontains $t) { return $false }
	} elseif ($Value -is [int] -or $Value -is [long] -or $Value -is [double] -or $Value -is [decimal]) {
		if ($Value -eq 1) { return $true }
		if ($Value -eq 0) { return $false }
	}
	$shown = if ($Value -is [string]) { '"' + $Value + '"' } else { "$Value" }
	[Console]::Error.WriteLine("[ERROR] $Key = ${shown}: expected true or false")
	exit 1
}

# Первый найденный ключ из $Keys (синонимы, без регистра) → ConvertTo-DslBool; не объект / нет ключа → $Default.
function Get-DslBool {
	param($Obj, [string[]]$Keys, [bool]$Default)
	if ($null -eq $Obj -or $Obj -is [string] -or $Obj -is [ValueType]) { return $Default }
	foreach ($k in $Keys) {
		if ($Obj -is [System.Collections.IDictionary]) {
			if ($Obj.Contains($k)) { return (ConvertTo-DslBool $Obj[$k] $k $Default) }
		} elseif ($Obj.PSObject.Properties[$k]) {
			return (ConvertTo-DslBool $Obj.PSObject.Properties[$k].Value $k $Default)
		}
	}
	return $Default
}

# --- Разбор пользовательского JSON ---
# Одна строка в stderr вместо дампа исключения ConvertFrom-Json (issue #80): агент по стектрейсу
# идёт чинить скрипт, а не свой вызов. $source — файл или параметр. $expected заполняем только
# для полиморфного входа: у файла подсказка была бы наполнителем. -Inline печатает ещё и то,
# что доехало: у файла такого вопроса нет — путь назван, позицию дал парсер, файл на диске.
# Возврат через запятую: без неё одноэлементный JSON-массив разворачивался бы в скаляр
# вторым анруллингом. Не Write-Output -NoEnumerate: pwsh 7.6 заворачивает им в List
# и одиночный объект (issue #136).

function ConvertFrom-JsonInput([string]$text, [string]$source, [string]$expected, [switch]$Inline) {
	try {
		# PS 5.1 на пустой строке отдаёт $null, а не ошибку — навык уходил дальше с $null,
		# тогда как py-порт падал. Проверяем сами, чтобы порты вели себя одинаково.
		if ([string]::IsNullOrWhiteSpace($text)) { throw 'input is empty' }
		# pwsh 7+ сам разворачивает массив верхнего уровня ([x] → x, [] → $null). Ключ -NoEnumerate
		# появился там же: в 5.1 и pwsh 6 его нет, поэтому спрашиваем командлет, а не версию.
		$cfj = @{}
		$cfjKeys = (Get-Command ConvertFrom-Json).Parameters
		if ($cfjKeys.ContainsKey('NoEnumerate')) { $cfj.NoEnumerate = $true }
		# pwsh 7.5+ без -DateKind String превращает ISO-строки дат в DateTime, и в XML уходит формат
		# локали; в 5.1 и pwsh до 7.5 ключа нет (5.1 даты и так не трогает).
		if ($cfjKeys.ContainsKey('DateKind')) { $cfj.DateKind = 'String' }
		$parsed = $text | ConvertFrom-Json @cfj
	} catch {
		$what = if ($expected) { "$source expects $expected" } else { "Invalid JSON in $source" }
		if ($Inline) {
			$got = ($text -replace '\s+', ' ').Trim()
			$label = 'got'
			if (-not $got) { $got = '(empty)' }
			elseif ($got.Length -gt 60) { $label = 'got (first 60 chars)'; $got = $got.Substring(0, 60) }
			$what = "${what}, ${label}: ${got}"
		}
		[Console]::Error.WriteLine("[ERROR] ${what} ($($_.Exception.Message))")
		exit 1
	}
	return ,$parsed
}

# --- Чтение входного JSON-файла ---
# Кодировку берём из BOM — это объявление самого файла, а не догадка. Без BOM ждём строгий UTF-8:
# Get-Content -Encoding UTF8 на файле в cp1251 тихо меняет кириллицу на U+FFFD, JSON после этого
# разбирается успешно, и в конфигурацию уезжает имя из «замен». Кодовую страницу не подбираем:
# угаданное имя уйдёт в метаданные так же молча.
function Read-JsonInputFile([string]$path) {
	# Проверка здесь, а не по навыкам: часть навыков проверяла путь сама, часть — нет, и один и тот
	# же промах давал то внятную строку, то дамп MethodInvocationException. Навыки со своей
	# проверкой срабатывают раньше и сохраняют свой текст.
	if (-not (Test-Path -LiteralPath $path)) {
		[Console]::Error.WriteLine("[ERROR] File not found: $path")
		exit 1
	}
	if (Test-Path -LiteralPath $path -PathType Container) {
		[Console]::Error.WriteLine("[ERROR] Expected a JSON file, got a directory: $path")
		exit 1
	}
	$bytes = [System.IO.File]::ReadAllBytes($path)
	if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
		return [System.Text.Encoding]::UTF8.GetString($bytes, 3, $bytes.Length - 3)
	}
	if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
		return [System.Text.Encoding]::Unicode.GetString($bytes, 2, $bytes.Length - 2)
	}
	if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF) {
		return [System.Text.Encoding]::BigEndianUnicode.GetString($bytes, 2, $bytes.Length - 2)
	}
	try {
		return (New-Object System.Text.UTF8Encoding($false, $true)).GetString($bytes)
	} catch {
		$detail = if ($_.Exception.InnerException) { $_.Exception.InnerException.Message } else { $_.Exception.Message }
		[Console]::Error.WriteLine("[ERROR] ${path} is not valid UTF-8: ${detail} - save the file as UTF-8, or add a BOM if it is UTF-16")
		exit 1
	}
}
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# ============================================================
# Section 1: Parameters + loading
# ============================================================

# --- Mode validation ---
if ($DefinitionFile -and $Operation) {
	Write-Error "Cannot use both -DefinitionFile and -Operation"
	exit 1
}
if (-not $DefinitionFile -and -not $Operation) {
	Write-Error "Either -DefinitionFile or -Operation is required"
	exit 1
}

# --- Enum value normalization (same as meta-compile) ---
$script:enumValueAliases = @{
	"Balances" = "Balance"; "Остатки" = "Balance"; "Обороты" = "Turnovers"
	"RecordSubordinate" = "RecorderSubordinate"; "Subordinate" = "RecorderSubordinate"
	"ПодчинениеРегистратору" = "RecorderSubordinate"; "Независимый" = "Independent"
	"NotDependOnCalculationTypes" = "DontUse"; "NoDependence" = "DontUse"; "NotUsed" = "DontUse"
	"Depend" = "OnActionPeriod"; "ПоПериодуДействия" = "OnActionPeriod"
	"None" = "Nonperiodical"; "Daily" = "Day"; "Monthly" = "Month"
	"Quarterly" = "Quarter"; "Yearly" = "Year"
	"Непериодический" = "Nonperiodical"; "Секунда" = "Second"; "День" = "Day"; "Месяц" = "Month"
	"Квартал" = "Quarter"; "Год" = "Year"
	"ПозицияРегистратора" = "RecorderPosition"
	"Автоматический" = "Automatic"; "Управляемый" = "Managed"
	"Использовать" = "Use"; "НеИспользовать" = "DontUse"
	"Разрешить" = "Allow"; "Запретить" = "Deny"
	"ВДиалоге" = "InDialog"; "ВСписке" = "InList"; "ОбаСпособа" = "BothWays"
	"ВВидеНаименования" = "AsDescription"; "ВВидеКода" = "AsCode"
	"НеПроверять" = "DontCheck"; "Ошибка" = "ShowError"
	"НеИндексировать" = "DontIndex"; "Индексировать" = "Index"
	"ИндексироватьСДопУпорядочиванием" = "IndexWithAdditionalOrder"
}

$script:validEnumValues = @{
	"RegisterType"                   = @("Balance","Turnovers")
	"WriteMode"                      = @("Independent","RecorderSubordinate")
	"InformationRegisterPeriodicity" = @("Nonperiodical","Second","Day","Month","Quarter","Year","RecorderPosition")
	"DependenceOnCalculationTypes"   = @("DontUse","OnActionPeriod","OnRegistrationPeriod")
	# AutomaticAndManaged — только у внешнего источника данных и его таблиц.
	"DataLockControlMode"            = @("Automatic","Managed","AutomaticAndManaged")
	"FullTextSearch"                 = @("Use","DontUse")
	"DataHistory"                    = @("Use","DontUse")
	"DefaultPresentation"            = @("AsDescription","AsCode")
	# Уточнение по виду объекта («Вид.Свойство») — проверяется раньше общего списка. AsNumber
	# («в виде номера») есть только у задачи: у справочника и прочих платформа его отвергает
	# («Неверное значение перечисления», 8.3.24 и 8.5.1).
	"Task.DefaultPresentation"       = @("AsDescription","AsNumber")
	"Posting"                        = @("Allow","Deny")
	"RealTimePosting"                = @("Allow","Deny")
	"EditType"                       = @("InDialog","InList","BothWays")
	"HierarchyType"                  = @("HierarchyFoldersAndItems","HierarchyOfItems")
	"CodeType"                       = @("String","Number")
	"CodeAllowedLength"              = @("Variable","Fixed")
	"NumberType"                     = @("String","Number")
	"NumberAllowedLength"            = @("Variable","Fixed")
	"RegisterRecordsDeletion"        = @("AutoDelete","AutoDeleteOnUnpost","AutoDeleteOff")
	"RegisterRecordsWritingOnPost"   = @("WriteModified","WriteSelected")
	"ReturnValuesReuse"              = @("DontUse","DuringRequest","DuringSession")
	"ReuseSessions"                  = @("DontUse","Use","AutoUse")
	"FillChecking"                   = @("DontCheck","ShowError")
	"Indexing"                       = @("DontIndex","Index","IndexWithAdditionalOrder")
	# Значения — по XSD платформы; не встреченные в выгрузках БП/УНФ/ERP подтверждены загрузкой и
	# выгрузкой на 8.3.24 и 8.5.1. Имя с разным смыслом у разных владельцев — только ключом «Контекст.Свойство».
	"ChoiceFoldersAndItems"             = @("Items","Folders","FoldersAndItems")
	"NumberPeriodicity"                 = @("Nonperiodical","Year","Quarter","Month","Day")
	"ParameterUseMode"                  = @("Single","Multiple")
	"Representation"                    = @("Auto","Text","Picture","PictureAndText")
	"OnMainServerUnavalableBehavior"    = @("Auto","MakeDisable","DontChangeBehavior")
	"FormType"                          = @("Managed","Ordinary")
	"MoveBoundaryOnPosting"             = @("DontMove","Move")
	"SequenceFilling"                   = @("AutoFill","AutoFillOff")
	"TaskNumberAutoPrefix"              = @("BusinessProcessNumber","DontUse")
	"AutoUse"                           = @("DontUse","Use")
	"DataSeparation"                    = @("DontUse","Separate")
	"UsersSeparation"                   = @("DontUse","Separate")
	"AuthenticationSeparation"          = @("DontUse","Separate")
	"ConfigurationExtensionsSeparation" = @("DontUse","Separate")
	"SeparatedDataUse"                  = @("Independently","IndependentlyAndSimultaneously")
	"TemplateType"                      = @("SpreadsheetDocument","BinaryData","ActiveDocument","HTMLDocument","TextDocument","GeographicalSchema","GraphicalSchema","DataCompositionSchema","DataCompositionAppearanceTemplate","AddIn")
	"UseInInterfaceCompatibilityMode"   = @("Any","Taxi","Version85")
	"TypeReductionMode"                 = @("TransformValues","DeleteData","Deny")
	"TransactionsIsolationLevel"        = @("Auto","ReadUncommitted","ReadCommitted","RepeatableRead","Serializable")
	"TableType"                         = @("Table","Expression")
	"TableDataType"                     = @("NonobjectData","ObjectData")
	"ChoiceDataGetModeOnInputByString"  = @("Directly","Background")
	"HTTPMethod"                        = @("GET","HEAD","PUT","POST","DELETE","PATCH","MERGE","OPTIONS","TRACE","CONNECT","PROPFIND","PROPPATCH","MOVE","COPY","LOCK","UNLOCK","MKCOL","Any")
	"TransferDirection"                 = @("In","Out","InOut")
	"ValueChange"                       = @("Clear","DontChange")
	# QuickChoice у справочника и других ссылочных — булево; перечислением он бывает здесь:
	"Constant.QuickChoice"              = @("Auto","Use","DontUse")
	"CommonAttribute.QuickChoice"       = @("Auto","Use","DontUse")
	"Attribute.QuickChoice"             = @("Auto","Use","DontUse")
	# Use: у реквизита и ТЧ — для групп/элементов; у состава общего реквизита — Auto/Use/DontUse;
	# у регламентного задания — булево, у параметра функциональных опций — список (общего ключа нет).
	"Attribute.Use"                     = @("ForItem","ForFolder","ForFolderAndItem")
	"TabularSection.Use"                = @("ForItem","ForFolder","ForFolderAndItem")
	"CommonAttributeContent.Use"        = @("Auto","Use","DontUse")
	# Свойства объекта, которые модель меняет через modify-property и свойства реквизита — как в meta-compile
	"Category"                          = @("NavigationPanel","ActionsPanel","FormCommandBar","FormNavigationPanel")
	"ChoiceHistoryOnInput"              = @("Auto","DontUse")
	"ChoiceMode"                        = @("BothWays","QuickChoice","FromForm")
	"CodeSeries"                        = @("WholeCatalog","WithinSubordination","WithinOwnerSubordination","WholeCharacteristicKind","WholeChartOfAccounts")
	"CreateOnInput"                     = @("Auto","Use","DontUse")
	"FullTextSearchOnInputByString"     = @("Use","DontUse")
	"PredefinedDataUpdate"              = @("Auto","DontAutoUpdate","AutoUpdate")
	"SearchStringModeOnInputByString"   = @("Begin","AnyPart")
	"SubordinationUse"                  = @("ToItems","ToFolders","ToFoldersAndItems")
}

function Normalize-EnumValue {
	param([string]$propName, [string]$value)
	$valid = $script:validEnumValues["$script:objType.$propName"]
	if (-not $valid) { $valid = $script:validEnumValues[$propName] }
	# 1. Check alias dictionary — silent auto-correct. Словарь общий для всех свойств: у свойства со
	# списком алиас берётся, только если его результат в списке (иначе «None» дало бы Nonperiodical везде)
	if ($script:enumValueAliases.ContainsKey($value)) {
		$aliased = $script:enumValueAliases[$value]
		if (-not $valid -or $valid -ccontains $aliased) { return $aliased }
	}
	# 2. Case-insensitive match against valid values — silent. Список вида объекта — раньше общего.
	if ($valid) {
		foreach ($v in $valid) {
			if ($v -ieq $value) { return $v }
		}
		# 3. Known property, unknown value — error with hint
		Write-Error "Invalid value '$value' for property '$propName'. Valid values: $($valid -join ', ')"
		exit 1
	}
	# 4. Unknown property — pass-through (no validation data)
	return $value
}

# --- Load JSON definition (DefinitionFile mode) ---
$def = $null
if ($DefinitionFile) {
	if (-not (Test-Path $DefinitionFile)) {
		Write-Error "Definition file not found: $DefinitionFile"
		exit 1
	}
	$jsonText = Read-JsonInputFile $DefinitionFile
	$def = ConvertFrom-JsonInput $jsonText $DefinitionFile
}

# --- Resolve object path ---
if (Test-Path $ObjectPath -PathType Container) {
	$dirName = Split-Path $ObjectPath -Leaf
	$candidate = Join-Path $ObjectPath "$dirName.xml"
	$sibling = Join-Path (Split-Path $ObjectPath) "$dirName.xml"
	if (Test-Path $candidate) {
		$ObjectPath = $candidate
	} elseif (Test-Path $sibling) {
		$ObjectPath = $sibling
	} else {
		Write-Error "Directory given but no $dirName.xml found inside or as sibling"
		exit 1
	}
}
# File not found — check Dir/Name/Name.xml → Dir/Name.xml
if (-not (Test-Path $ObjectPath)) {
	$fileName = [System.IO.Path]::GetFileNameWithoutExtension($ObjectPath)
	$parentDir = Split-Path $ObjectPath
	$parentDirName = Split-Path $parentDir -Leaf
	if ($fileName -eq $parentDirName) {
		$candidate = Join-Path (Split-Path $parentDir) "$fileName.xml"
		if (Test-Path $candidate) { $ObjectPath = $candidate }
	}
}
if (-not (Test-Path $ObjectPath)) {
	Write-Error "Object file not found: $ObjectPath"
	exit 1
}
$resolvedPath = (Resolve-Path $ObjectPath).ProviderPath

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

Assert-EditAllowed $resolvedPath 'editable'

# --- Load XML ---
$script:xmlDoc = New-Object System.Xml.XmlDocument
$script:xmlDoc.PreserveWhitespace = $true
$script:xmlDoc.Load($resolvedPath)

# --- Counters ---
$script:addCount = 0
$script:removeCount = 0
$script:modifyCount = 0
$script:warnCount = 0

function Warn($msg) {
	Write-Host "[WARN] $msg" -ForegroundColor Yellow
	$script:warnCount++
}

function Info($msg) {
	Write-Host "[INFO] $msg" -ForegroundColor Cyan
}

# Операцию выполнить нельзя: в stderr и exit 1 до сохранения — файл не меняется.
# Console.Error, а не Write-Error: под ErrorActionPreference=Stop тот бросает исключение.
function Die($msg) {
	[Console]::Error.WriteLine($msg)
	exit 1
}

# Побочные файлы (таблица внешнего источника, модуль команды, предопределённые) пишутся после
# основного XML: отказ посреди определения не оставляет на диске ни одного изменения.
$script:pendingWrites = [ordered]@{}

function Test-PendingOrFile([string]$path) {
	return ($script:pendingWrites.Contains($path) -or (Test-Path $path))
}

# ============================================================
# Section 2: Detect object type
# ============================================================

$root = $script:xmlDoc.DocumentElement

# Префикс пространства current-config, объявленный в КОРНЕ файла (у платформы — cfg).
# Ищем по объявлениям корня, а не через GetPrefixOfNamespace: ссылочный тип живёт в
# ТЕКСТЕ узла, поэтому XML-слой этот префикс не отслеживает. $null = корень URI не
# объявляет → эмиттер остаётся на самодостаточной локальной форме.
# Версия формата правимого файла — из его же корня. Нужна эмиттерам: часть свойств
# появилась в поздних версиях (напр. <Color> у значения перечисления — в 2.21).
$script:formatVersion = $root.GetAttribute("version")
if (-not $script:formatVersion) { $script:formatVersion = "2.17" }
$script:isFormat221 = ($script:formatVersion -match '^(\d+)\.(\d+)$') -and ([int]$Matches[1] * 100 + [int]$Matches[2]) -ge 221
$script:formatRank = if ($script:formatVersion -match '^(\d+)\.(\d+)$') { [int]$Matches[1] * 100 + [int]$Matches[2] } else { 217 }

$script:cfgUri = 'http://v8.1c.ru/8.1/data/enterprise/current-config'
$script:cfgPrefix = $null
foreach ($a in $root.Attributes) {
	if ($a.Prefix -eq 'xmlns' -and $a.Value -eq $script:cfgUri) { $script:cfgPrefix = $a.LocalName; break }
}

if ($root.LocalName -ne "MetaDataObject") {
	Write-Error "Root element must be MetaDataObject, got: $($root.LocalName)"
	exit 1
}

# Find the first child element — this is the object type element
$script:objElement = $null
foreach ($child in $root.ChildNodes) {
	if ($child.NodeType -eq 'Element') {
		$script:objElement = $child
		break
	}
}
if (-not $script:objElement) {
	Write-Error "No object element found under MetaDataObject"
	exit 1
}

$script:objType = $script:objElement.LocalName
$script:mdNs = $script:objElement.NamespaceURI

# Find Properties and ChildObjects
$script:propertiesEl = $null
$script:childObjectsEl = $null
foreach ($child in $script:objElement.ChildNodes) {
	if ($child.NodeType -ne 'Element') { continue }
	if ($child.LocalName -eq "Properties") { $script:propertiesEl = $child }
	if ($child.LocalName -eq "ChildObjects") { $script:childObjectsEl = $child }
}

if (-not $script:propertiesEl) {
	Write-Error "No <Properties> found in $($script:objType)"
	exit 1
}

# Extract object name
$script:objName = ""
foreach ($child in $script:propertiesEl.ChildNodes) {
	if ($child.NodeType -eq 'Element' -and $child.LocalName -eq "Name") {
		$script:objName = $child.InnerText.Trim()
		break
	}
}

Info "Object: $($script:objType).$($script:objName)"

# ============================================================
# Section 3: Synonym tables
# ============================================================

# Operation synonyms
$script:operationSynonyms = @{
	"add" = "add"; "добавить" = "add"
	"remove" = "remove"; "удалить" = "remove"
	"modify" = "modify"; "изменить" = "modify"
}

# Child type synonyms
$script:childTypeSynonyms = @{
	"attributes" = "attributes"; "реквизиты" = "attributes"; "attrs" = "attributes"
	"tabularsections" = "tabularSections"; "табличныечасти" = "tabularSections"; "тч" = "tabularSections"; "ts" = "tabularSections"
	"dimensions" = "dimensions"; "измерения" = "dimensions"; "dims" = "dimensions"
	"resources" = "resources"; "ресурсы" = "resources"; "res" = "resources"
	"enumvalues" = "enumValues"; "значения" = "enumValues"; "values" = "enumValues"
	"columns" = "columns"; "графы" = "columns"; "колонки" = "columns"
	"forms" = "forms"; "формы" = "forms"
	"templates" = "templates"; "макеты" = "templates"
	"commands" = "commands"; "команды" = "commands"
	"properties" = "properties"; "свойства" = "properties"
	"fields" = "fields"; "поля" = "fields"
	"tables" = "tables"; "таблицы" = "tables"
	"functions" = "functions"; "функции" = "functions"
}

# Type synonyms (from meta-compile)
$script:typeSynonyms = New-Object System.Collections.Hashtable
$script:typeSynonyms["число"]    = "Number"
$script:typeSynonyms["строка"]   = "String"
$script:typeSynonyms["булево"]   = "Boolean"
$script:typeSynonyms["дата"]     = "Date"
$script:typeSynonyms["датавремя"]= "DateTime"
$script:typeSynonyms["хранилищезначения"] = "ValueStorage"
$script:typeSynonyms["number"]   = "Number"
$script:typeSynonyms["string"]   = "String"
$script:typeSynonyms["boolean"]  = "Boolean"
$script:typeSynonyms["date"]     = "Date"
$script:typeSynonyms["datetime"] = "DateTime"
$script:typeSynonyms["valuestorage"] = "ValueStorage"
$script:typeSynonyms["bool"]     = "Boolean"
# Reference synonyms
$script:typeSynonyms["справочникссылка"]             = "CatalogRef"
$script:typeSynonyms["документссылка"]               = "DocumentRef"
$script:typeSynonyms["перечислениессылка"]            = "EnumRef"
$script:typeSynonyms["плансчетовссылка"]              = "ChartOfAccountsRef"
$script:typeSynonyms["планвидовхарактеристикссылка"]  = "ChartOfCharacteristicTypesRef"
$script:typeSynonyms["планвидоврасчётассылка"]         = "ChartOfCalculationTypesRef"
$script:typeSynonyms["планвидоврасчетассылка"]         = "ChartOfCalculationTypesRef"
$script:typeSynonyms["планобменассылка"]               = "ExchangePlanRef"
$script:typeSynonyms["бизнеспроцессссылка"]            = "BusinessProcessRef"
$script:typeSynonyms["задачассылка"]                   = "TaskRef"
$script:typeSynonyms["определяемыйтип"]              = "DefinedType"
$script:typeSynonyms["definedtype"]                   = "DefinedType"
# Русские имена объектных типов, менеджеров и наборов записей — те самые метки, которые печатает
# meta-info. Без них раундтрип «прочитал вывод → подал на вход» рвался: `ДокументОбъект.Заказ` из
# источников подписки компилятор отвергал с «Неизвестный тип», хотя сам же печатал эту форму
# через meta-info. Аббревиатуры (ПВХ/ПВР, РС/РН/РБ/РР) приняты наравне с полными именами: вывод
# навыка сокращает долгие виды, чтобы в списке на сорок реквизитов не терялось имя объекта.
# Состав держит гард tests/skills/check-typeset-coverage.mjs.
$script:typeSynonyms["бизнеспроцессменеджер"]           = "BusinessProcessManager"
$script:typeSynonyms["бизнеспроцессобъект"]             = "BusinessProcessObject"
$script:typeSynonyms["документменеджер"]                = "DocumentManager"
$script:typeSynonyms["документобъект"]                  = "DocumentObject"
$script:typeSynonyms["журналдокументовменеджер"]        = "DocumentJournalManager"
$script:typeSynonyms["задачаменеджер"]                  = "TaskManager"
$script:typeSynonyms["задачаобъект"]                    = "TaskObject"
$script:typeSynonyms["константаменеджерзначения"]       = "ConstantValueManager"
$script:typeSynonyms["любаяссылка"]                     = "AnyRef"
$script:typeSynonyms["любаяссылкаиб"]                   = "AnyIBRef"
$script:typeSynonyms["наборзаписейперерасчета"]         = "RecalculationRecordSet"
$script:typeSynonyms["наборзаписейпоследовательности"]  = "SequenceRecordSet"
$script:typeSynonyms["наборзаписейрб"]                  = "AccountingRegisterRecordSet"
$script:typeSynonyms["наборзаписейрн"]                  = "AccumulationRegisterRecordSet"
$script:typeSynonyms["наборзаписейрр"]                  = "CalculationRegisterRecordSet"
$script:typeSynonyms["наборзаписейрс"]                  = "InformationRegisterRecordSet"
$script:typeSynonyms["обработкаменеджер"]               = "DataProcessorManager"
$script:typeSynonyms["отчетменеджер"]                   = "ReportManager"
$script:typeSynonyms["пврменеджер"]                     = "ChartOfCalculationTypesManager"
$script:typeSynonyms["пвробъект"]                       = "ChartOfCalculationTypesObject"
$script:typeSynonyms["пврссылка"]                       = "ChartOfCalculationTypesRef"
$script:typeSynonyms["пвхменеджер"]                     = "ChartOfCharacteristicTypesManager"
$script:typeSynonyms["пвхобъект"]                       = "ChartOfCharacteristicTypesObject"
$script:typeSynonyms["пвхссылка"]                       = "ChartOfCharacteristicTypesRef"
$script:typeSynonyms["перечислениеменеджер"]            = "EnumManager"
$script:typeSynonyms["планобменаменеджер"]              = "ExchangePlanManager"
$script:typeSynonyms["планобменаобъект"]                = "ExchangePlanObject"
$script:typeSynonyms["плансчетовменеджер"]              = "ChartOfAccountsManager"
$script:typeSynonyms["плансчетовобъект"]                = "ChartOfAccountsObject"
$script:typeSynonyms["регистрбухгалтериименеджер"]      = "AccountingRegisterManager"
$script:typeSynonyms["регистрнакопленияменеджер"]       = "AccumulationRegisterManager"
$script:typeSynonyms["регистррасчетаменеджер"]          = "CalculationRegisterManager"
$script:typeSynonyms["регистрсведенийменеджер"]         = "InformationRegisterManager"
$script:typeSynonyms["справочникменеджер"]              = "CatalogManager"
$script:typeSynonyms["справочникобъект"]                = "CatalogObject"
$script:typeSynonyms["характеристика"]                  = "Characteristic"
$script:typeSynonyms["catalogref"]                    = "CatalogRef"
$script:typeSynonyms["documentref"]                   = "DocumentRef"
$script:typeSynonyms["enumref"]                       = "EnumRef"

# Платформенные типы, требующие префикса v8: (коллекции/периоды, частые в реквизитах
# обработок и отчётов, где набор типов шире, чем у хранимых объектов). Копия реестра meta-compile.
$script:v8PlatformTypes = @("ValueTable","ValueTree","ValueList","ValueListType","StandardPeriod",
	"StandardBeginningDate","PointInTime","TypeDescription","FixedArray","FixedMap","FixedStructure")
# Ниже — записи, которых в этом навыке не было: словарь дополнен до набора meta-compile,
# который является авторитетом. Расхождение держит tests/skills/check-type-synonyms.mjs.
$script:typeSynonyms["время"] = "Time"
$script:typeSynonyms["time"] = "Time"
$script:typeSynonyms["base64binary"] = "BinaryData"
$script:typeSynonyms["binarydata"] = "BinaryData"
$script:typeSynonyms["двоичныеданные"] = "BinaryData"
$script:typeSynonyms["хранилищезначений"] = "ValueStorage"
$script:typeSynonyms["uuid"] = "UUID"
$script:typeSynonyms["уникальныйидентификатор"] = "UUID"
$script:typeSynonyms["integer"] = "Number(10,0)"
$script:typeSynonyms["int"] = "Number(10,0)"
$script:typeSynonyms["int4"] = "Number(10,0)"
$script:typeSynonyms["bigint"] = "Number(19,0)"
$script:typeSynonyms["int8"] = "Number(19,0)"
$script:typeSynonyms["smallint"] = "Number(5,0)"
$script:typeSynonyms["int2"] = "Number(5,0)"
$script:typeSynonyms["varchar"] = "String"
$script:typeSynonyms["character varying"] = "String"
$script:typeSynonyms["numeric"] = "Number"
$script:typeSynonyms["decimal"] = "Number"
$script:typeSynonyms["timestamp"] = "DateTime"
$script:typeSynonyms["bytea"] = "BinaryData"
$script:typeSynonyms["таблицазначений"] = "ValueTable"
$script:typeSynonyms["деревозначений"] = "ValueTree"
$script:typeSynonyms["списокзначений"] = "ValueListType"
$script:typeSynonyms["стандартныйпериод"] = "StandardPeriod"
$script:typeSynonyms["внешнийисточникданныхтаблицассылка"] = "ExternalDataSourceTableRef"

# ============================================================
# Section 4: Type system
# ============================================================

function Esc-Xml {
	param([string]$s)
	return $s.Replace('&','&amp;').Replace('<','&lt;').Replace('>','&gt;').Replace('"','&quot;')
}

function Split-CamelCase {
	param([string]$name)
	if (-not $name) { return $name }
	$result = [regex]::Replace($name, '([а-яё])([А-ЯЁ])', '$1 $2')
	$result = [regex]::Replace($result, '([a-z])([A-Z])', '$1 $2')
	if ($result.Length -gt 1) {
		$result = $result.Substring(0,1) + $result.Substring(1).ToLower()
	}
	return $result
}

function New-Guid-String {
	return [System.Guid]::NewGuid().ToString()
}

function Resolve-TypeStr {
	param([string]$typeStr)
	if (-not $typeStr) { return $typeStr }

	# Прощающий ввод: ведущий префикс приходит копипастой из выгрузки. Без срезания он ломает
	# поиск в словаре — русское имя типа остаётся непереведённым, и платформа отвечает
	# «Неизвестное имя типа». cfg: снимаем всегда — он однозначно означает текущую конфигурацию.
	# Сгенерированный dNpM: (в корпусе на этом URI встречаются d4p1, d5p1, d6p1 — имя префикса
	# платформа выдаёт по порядку объявления) снимаем ТОЛЬКО у ссылочных типов, с точкой:
	# сам по себе префикс многозначен — в формах d5p1:Chart, d5p1:TextDocument,
	# d5p1:GeographicalSchema адресуют чужие пространства имён, и там он часть значения.
	if ($typeStr.StartsWith('cfg:')) {
		$typeStr = $typeStr.Substring(4)
	} elseif ($typeStr.Contains('.') -and $typeStr -match '^d\d+p\d+:') {
		$typeStr = $typeStr.Substring($typeStr.IndexOf(':') + 1)
	}

	# Хвосты, которые дописывает вывод meta-info к множествам типов: суффикс обобщённого метатипа
	# и счётчик состава. Копипаста строки оттуда — обычный путь, поэтому хвост снимаем молча.
	# Срезаем ТОЛЬКО эти известные формы: круглые скобки заняты параметризованными типами
	# (Число(15,2)), слепой срез скобок сломал бы их.
	$typeStr = ($typeStr -replace '\s*\((?:все|all)\)\s*$', '').Trim()
	$typeStr = ($typeStr -replace '\s*[—-]\s*(?:типов|types):\s*\d+\s*$', '').Trim()
	$typeStr = ($typeStr -replace '\s*\((?:типов|types):\s*\d+\)\s*$', '').Trim()

	# Параметризованные типы: Number(15,2), Строка(100)
	if ($typeStr -match '^([^(]+)\((.+)\)$') {
		$baseName = $Matches[1].Trim()
		$params = $Matches[2]
		$resolved = $script:typeSynonyms[$baseName.ToLower()]
		if ($resolved) { return "$resolved($params)" }
		return $typeStr
	}

	# Ссылочные типы: СправочникСсылка.Организации → CatalogRef.Организации
	if ($typeStr.Contains('.')) {
		$dotIdx = $typeStr.IndexOf('.')
		$prefix = $typeStr.Substring(0, $dotIdx)
		$suffix = $typeStr.Substring($dotIdx)  # includes the dot
		$resolved = $script:typeSynonyms[$prefix.ToLower()]
		if ($resolved) { return "$resolved$suffix" }
		return $typeStr
	}

	# Простое имя
	$resolved = $script:typeSynonyms[$typeStr.ToLower()]
	if ($resolved) { return $resolved }
	return $typeStr
}

# Разбор примитивного типа DSL: Number / String / Date / DateTime / Time — с синонимами
# (decimal, numeric, Число, Строка, Дата …), в любом регистре, с пробелами в скобках.
# Тело общее у всех навыков-компиляторов (семья в check-inline-drift); умолчание для голого типа
# зависит от места (хранимый реквизит — 10,0 и 10, СКД — без ограничения) и приходит аргументами.
# Возврат: $null — не примитив (ссылки, Boolean, …); @{ Error } — база примитива узнана, а
# параметры нет (вызывающий сообщает ошибку своим способом); иначе описание квалификаторов.
function Parse-PrimitiveType {
	param([string]$typeStr, [int]$defDigits, [int]$defFraction, [int]$defLength)
	if ($typeStr -notmatch '^\s*([^\s(]+)\s*(\(.*)?$') { return $null }
	$rest = if ($Matches.ContainsKey(2)) { $Matches[2] } else { '' }
	$kind = switch -exact ($Matches[1].ToLowerInvariant()) {
		'number' { 'Number' } 'decimal' { 'Number' } 'numeric' { 'Number' } 'число' { 'Number' }
		'string' { 'String' } 'строка' { 'String' }
		'date' { 'Date' } 'дата' { 'Date' } 'datetime' { 'DateTime' } 'датавремя' { 'DateTime' }
		'time' { 'Time' } 'время' { 'Time' }
		default { $null }
	}
	if (-not $kind) { return $null }
	$bad = @{ Error = ("Invalid type '$typeStr'. Expected Number, Number(D), Number(D,F), Number(D,F,nonneg), " +
		"String, String(N), String(N,fixed), Date, DateTime, Time") }
	$parts = @()
	if ($rest) {
		if ($rest -notmatch '^\((.*)\)\s*$') { return $bad }
		$parts = @($Matches[1] -split ',' | ForEach-Object { $_.Trim().ToLowerInvariant() })
	}
	if ($kind -eq 'Number') {
		$sign = 'Any'
		if ($parts.Count -gt 0 -and ($parts[-1] -eq 'nonneg' -or $parts[-1] -eq 'any')) {
			if ($parts[-1] -eq 'nonneg') { $sign = 'Nonnegative' }
			$parts = @(if ($parts.Count -gt 1) { $parts[0..($parts.Count - 2)] })
		}
		if ($parts.Count -gt 2) { return $bad }
		foreach ($p in $parts) { if ($p -notmatch '^[0-9]{1,9}$') { return $bad } }
		$d = if ($parts.Count -ge 1) { [int]$parts[0] } else { $defDigits }
		$f = if ($parts.Count -ge 2) { [int]$parts[1] } elseif ($parts.Count -eq 1) { 0 } else { $defFraction }
		# Дробная часть у числа без ограничения (0,F) платформа молча обнуляет — это ошибка ввода
		if ($d -gt 38 -or $f -gt $d) { return $bad }
		return @{ Kind = 'Number'; Digits = $d; Fraction = $f; Sign = $sign }
	}
	if ($kind -eq 'String') {
		$allowed = 'Variable'
		if ($parts.Count -eq 2) {
			if ($parts[1] -eq 'fixed' -or $parts[1] -eq 'fix') { $allowed = 'Fixed' }
			elseif ($parts[1] -ne 'variable') { return $bad }
		}
		if ($parts.Count -gt 2 -or ($parts.Count -ge 1 -and $parts[0] -notmatch '^[0-9]{1,9}$')) { return $bad }
		$len = if ($parts.Count -ge 1) { [int]$parts[0] } else { $defLength }
		# Фиксированную длину у неограниченной строки платформа молча снимает — это ошибка ввода
		if ($allowed -eq 'Fixed' -and $len -eq 0) { return $bad }
		return @{ Kind = 'String'; Length = $len; Allowed = $allowed }
	}
	if ($parts.Count -gt 0) { return $bad }
	return @{ Kind = 'Date'; Fractions = $kind }
}

function Build-TypeContentXml {
	param([string]$indent, [string]$typeStr)
	if (-not $typeStr) { return "" }

	# Composite type: "Type1 + Type2 + Type3"
	if ($typeStr.Contains(' + ')) {
		$parts = $typeStr -split '\s*\+\s*'
		$sb = New-Object System.Text.StringBuilder
		foreach ($part in $parts) {
			$inner = Build-TypeContentXml $indent $part.Trim()
			if ($inner) { $sb.AppendLine($inner) | Out-Null }
		}
		return $sb.ToString().TrimEnd("`r","`n")
	}

	$typeStr = Resolve-TypeStr $typeStr
	$sb = New-Object System.Text.StringBuilder

	# Boolean
	if ($typeStr -eq "Boolean") {
		$sb.AppendLine("$indent<v8:Type>xs:boolean</v8:Type>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# ValueStorage (ХранилищеЗначения) — v8:ValueStorage. xs:base64Binary платформа читает как ДвоичныеДанные.
	if ($typeStr -eq "ValueStorage") {
		$sb.AppendLine("$indent<v8:Type>v8:ValueStorage</v8:Type>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Примитивы: String / Number / Date / DateTime / Time. Голый тип хранимого реквизита — String(10)
	# и Number(10,0), как в meta-compile.
	$prim = Parse-PrimitiveType $typeStr 10 0 10
	if ($prim) {
		if ($prim.Error) { Write-Error $prim.Error; exit 1 }
		if ($prim.Kind -eq 'String') {
			$sb.AppendLine("$indent<v8:Type>xs:string</v8:Type>") | Out-Null
			$sb.AppendLine("$indent<v8:StringQualifiers>") | Out-Null
			$sb.AppendLine("$indent`t<v8:Length>$($prim.Length)</v8:Length>") | Out-Null
			$sb.AppendLine("$indent`t<v8:AllowedLength>$($prim.Allowed)</v8:AllowedLength>") | Out-Null
			$sb.AppendLine("$indent</v8:StringQualifiers>") | Out-Null
		} elseif ($prim.Kind -eq 'Number') {
			$sb.AppendLine("$indent<v8:Type>xs:decimal</v8:Type>") | Out-Null
			$sb.AppendLine("$indent<v8:NumberQualifiers>") | Out-Null
			$sb.AppendLine("$indent`t<v8:Digits>$($prim.Digits)</v8:Digits>") | Out-Null
			$sb.AppendLine("$indent`t<v8:FractionDigits>$($prim.Fraction)</v8:FractionDigits>") | Out-Null
			$sb.AppendLine("$indent`t<v8:AllowedSign>$($prim.Sign)</v8:AllowedSign>") | Out-Null
			$sb.AppendLine("$indent</v8:NumberQualifiers>") | Out-Null
		} else {
			$sb.AppendLine("$indent<v8:Type>xs:dateTime</v8:Type>") | Out-Null
			$sb.AppendLine("$indent<v8:DateQualifiers>") | Out-Null
			$sb.AppendLine("$indent`t<v8:DateFractions>$($prim.Fractions)</v8:DateFractions>") | Out-Null
			$sb.AppendLine("$indent</v8:DateQualifiers>") | Out-Null
		}
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# UUID
	if ($typeStr -eq "UUID") {
		$sb.AppendLine("$indent<v8:Type>v8:UUID</v8:Type>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# BinaryData — xs:base64Binary СО своими квалификаторами (в отличие от ХранилищаЗначения).
	# Формы и умолчание — как в meta-compile, который здесь авторитет системы типов.
	if ($typeStr -match '^BinaryData(\(|$)') {
		$bm = [regex]::Match($typeStr, '^BinaryData(\((\d+)(,\s*(fixed|variable))?\))?$', 'IgnoreCase')
		if (-not $bm.Success) {
			Write-Error "Неверный тип '$typeStr': ждётся BinaryData, BinaryData(Длина) или BinaryData(Длина,fixed|variable)."
			exit 1
		}
		$blen = if ($bm.Groups[2].Success) { $bm.Groups[2].Value } else { "4294967292" }
		$ballowed = if ($bm.Groups[4].Success) { if ($bm.Groups[4].Value.ToLowerInvariant() -eq "fixed") { "Fixed" } else { "Variable" } }
			elseif ($bm.Groups[2].Success) { "Variable" } else { "Fixed" }
		$sb.AppendLine("$indent<v8:Type>xs:base64Binary</v8:Type>") | Out-Null
		$sb.AppendLine("$indent<v8:BinaryDataQualifiers>") | Out-Null
		$sb.AppendLine("$indent`t<v8:Length>$blen</v8:Length>") | Out-Null
		$sb.AppendLine("$indent`t<v8:AllowedLength>$ballowed</v8:AllowedLength>") | Out-Null
		$sb.AppendLine("$indent</v8:BinaryDataQualifiers>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Платформенные типы (коллекции/периоды) — префикс v8:, объявлен в шапке файла.
	if ($script:v8PlatformTypes -contains $typeStr) {
		$sb.AppendLine("$indent<v8:Type>v8:$typeStr</v8:Type>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Характеристика ПВХ — множество типов, как и ОпределяемыйТип.
	if ($typeStr -match '^Characteristic\.(.+)$') {
		$sb.AppendLine("$indent<v8:TypeSet>cfg:$typeStr</v8:TypeSet>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Голый метатип-категория без имени объекта — «любой объект категории», это TypeSet.
	if ($typeStr -match '^(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|ChartOfCalculationTypesRef|ExchangePlanRef|BusinessProcessRef|TaskRef|AnyRef|AnyIBRef)$') {
		$sb.AppendLine("$indent<v8:TypeSet>cfg:$typeStr</v8:TypeSet>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# DefinedType
	if ($typeStr -match '^DefinedType\.(.+)$') {
		$dtName = $Matches[1]
		$sb.AppendLine("$indent<v8:TypeSet>cfg:DefinedType.$dtName</v8:TypeSet>") | Out-Null
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Ссылочные типы — префиксом, объявленным в КОРНЕ файла (у платформы это cfg).
	# Раньше здесь всегда объявлялся локальный xmlns:d5p1 на тот же URI, что уже есть
	# в шапке: платформа принимала, но при цикле «загрузить в базу → выгрузить»
	# переписывала каждый ссылочный тип в cfg: — diff-шум на ровном месте.
	# Если корень URI не объявляет (файл не от платформы), остаёмся на самодостаточной
	# локальной форме: префикс тут — ТЕКСТ узла, XML-слой про него не знает и сам
	# объявление не добавит, так что иначе получился бы неразрешимый префикс.
	if ($typeStr -match '^(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|ChartOfCalculationTypesRef|ExchangePlanRef|BusinessProcessRef|BusinessProcessRoutePointRef|TaskRef|ExternalDataSourceTableRef)\.(.+)$') {
		if ($script:cfgPrefix) {
			$sb.AppendLine("$indent<v8:Type>$($script:cfgPrefix):$typeStr</v8:Type>") | Out-Null
		} else {
			$sb.AppendLine("$indent<v8:Type xmlns:d5p1=`"$script:cfgUri`">d5p1:$typeStr</v8:Type>") | Out-Null
		}
		return $sb.ToString().TrimEnd("`r","`n")
	}

	# Fallback
	$sb.AppendLine("$indent<v8:Type>$typeStr</v8:Type>") | Out-Null
	return $sb.ToString().TrimEnd("`r","`n")
}

function Build-ValueTypeXml {
	param([string]$indent, [string]$typeStr)
	$inner = Build-TypeContentXml "$indent`t" $typeStr
	return "$indent<Type>`r`n$inner`r`n$indent</Type>"
}

function Build-FillValueXml {
	param([string]$indent, [string]$typeStr)
	if (-not $typeStr) {
		return "$indent<FillValue xsi:nil=`"true`"/>"
	}
	$typeStr = Resolve-TypeStr $typeStr
	if ($typeStr -eq "Boolean") {
		return "$indent<FillValue xsi:type=`"xs:boolean`">false</FillValue>"
	}
	if ($typeStr -match '^String') {
		return "$indent<FillValue xsi:type=`"xs:string`"/>"
	}
	if ($typeStr -match '^Number') {
		return "$indent<FillValue xsi:type=`"xs:decimal`">0</FillValue>"
	}
	return "$indent<FillValue xsi:nil=`"true`"/>"
}

function Build-MLTextXml {
	param([string]$indent, [string]$tag, $text)
	# Строка → один язык (ru); объект/словарь { "ru": ..., "en": ... } → по элементу на язык.
	$pairs = @()
	if ($text -is [System.Collections.IDictionary]) {
		foreach ($k in $text.Keys) { $pairs += ,@("$k", "$($text[$k])") }
	} elseif ($text -is [System.Management.Automation.PSCustomObject]) {
		foreach ($p in $text.PSObject.Properties) { $pairs += ,@("$($p.Name)", "$($p.Value)") }
	} elseif ("$text") {
		$pairs += ,@("ru", "$text")
	}
	if ($pairs.Count -eq 0) {
		return "$indent<$tag/>"
	}
	$lines = @("$indent<$tag>")
	foreach ($pr in $pairs) {
		$lines += "$indent`t<v8:item>"
		$lines += "$indent`t`t<v8:lang>$($pr[0])</v8:lang>"
		$lines += "$indent`t`t<v8:content>$(Esc-XmlText $pr[1])</v8:content>"
		$lines += "$indent`t</v8:item>"
	}
	$lines += "$indent</$tag>"
	return $lines -join "`r`n"
}

# ============================================================
# Section 5: DOM helpers
# ============================================================

$script:metaNs = "http://v8.1c.ru/8.3/MDClasses"
$script:xrNs = "http://v8.1c.ru/8.3/xcf/readable"
$script:v8Ns = "http://v8.1c.ru/8.1/data/core"

function Import-Fragment([string]$xmlString) {
	$wrapper = @"
<_W xmlns="http://v8.1c.ru/8.3/MDClasses"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xmlns:v8="http://v8.1c.ru/8.1/data/core"
    xmlns:xr="http://v8.1c.ru/8.3/xcf/readable"
    xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config"
    xmlns:app="http://v8.1c.ru/8.2/managed-application/core"
    xmlns:ent="http://v8.1c.ru/8.1/data/enterprise"
    xmlns:xs="http://www.w3.org/2001/XMLSchema">$xmlString</_W>
"@
	$frag = New-Object System.Xml.XmlDocument
	$frag.PreserveWhitespace = $true
	$frag.LoadXml($wrapper)
	$nodes = @()
	foreach ($child in $frag.DocumentElement.ChildNodes) {
		if ($child.NodeType -eq 'Element') {
			$nodes += $script:xmlDoc.ImportNode($child, $true)
		}
	}
	return ,$nodes
}

function Get-ChildIndent($container) {
	# В контейнере с детьми первый пробельный узел — это отступ ПЕРЕД первым ребёнком.
	# В пустом (только что раскрытом) единственный пробельный узел — отступ ЗАКРЫВАЮЩЕГО
	# тега, то есть уровень самого контейнера: ребёнку нужен на табуляцию глубже. Без этой
	# поправки первый ребёнок вставал вровень с <ChildObjects>.
	$hasElements = $false
	foreach ($child in $container.ChildNodes) {
		if ($child.NodeType -eq 'Element') { $hasElements = $true; break }
	}
	foreach ($child in $container.ChildNodes) {
		if ($child.NodeType -eq 'Whitespace' -or $child.NodeType -eq 'SignificantWhitespace') {
			$text = $child.Value
			$found = $null
			if ($text -match '^\r?\n(\t+)$') { $found = $Matches[1] }
			elseif ($text -match '^\r?\n(\t+)') { $found = $Matches[1] }
			if ($null -ne $found) { return $(if ($hasElements) { $found } else { "$found`t" }) }
		}
	}
	# Fallback: count depth
	$depth = 0
	$current = $container
	while ($current -and $current -ne $script:xmlDoc.DocumentElement) {
		$depth++
		$current = $current.ParentNode
	}
	return "`t" * ($depth + 1)
}

function Insert-BeforeElement($container, $newNode, $refNode, $childIndent) {
	$ws = $script:xmlDoc.CreateWhitespace("`r`n$childIndent")
	if ($refNode) {
		$container.InsertBefore($ws, $refNode) | Out-Null
		$container.InsertBefore($newNode, $ws) | Out-Null
	} else {
		$trailing = $container.LastChild
		if ($trailing -and ($trailing.NodeType -eq 'Whitespace' -or $trailing.NodeType -eq 'SignificantWhitespace')) {
			$container.InsertBefore($ws, $trailing) | Out-Null
			$container.InsertBefore($newNode, $trailing) | Out-Null
		} else {
			$container.AppendChild($ws) | Out-Null
			$container.AppendChild($newNode) | Out-Null
			$parentIndent = if ($childIndent.Length -gt 1) { $childIndent.Substring(0, $childIndent.Length - 1) } else { "" }
			$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$parentIndent")
			$container.AppendChild($closeWs) | Out-Null
		}
	}
}

function Remove-NodeWithWhitespace($node) {
	$parent = $node.ParentNode
	$prev = $node.PreviousSibling
	$next = $node.NextSibling

	if ($prev -and ($prev.NodeType -eq 'Whitespace' -or $prev.NodeType -eq 'SignificantWhitespace')) {
		$parent.RemoveChild($prev) | Out-Null
	} elseif ($next -and ($next.NodeType -eq 'Whitespace' -or $next.NodeType -eq 'SignificantWhitespace')) {
		$parent.RemoveChild($next) | Out-Null
	}
	$parent.RemoveChild($node) | Out-Null
}

function Find-ElementByName($container, [string]$elemLocalName, [string]$nameValue) {
	foreach ($child in $container.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		if ($child.LocalName -ne $elemLocalName) { continue }
		# Look for Properties/Name or just Name child
		$propsEl = $null
		foreach ($gc in $child.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Properties") {
				$propsEl = $gc; break
			}
		}
		$searchIn = if ($propsEl) { $propsEl } else { $child }
		foreach ($gc in $searchIn.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Name" -and $gc.InnerText.Trim() -eq $nameValue) {
				return $child
			}
		}
	}
	return $null
}

function Ensure-ChildObjectsOpen {
	if ($script:childObjectsEl) {
		# Check if it's self-closing (no child elements)
		$hasElements = $false
		foreach ($ch in $script:childObjectsEl.ChildNodes) {
			if ($ch.NodeType -eq 'Element') { $hasElements = $true; break }
		}
		if (-not $hasElements) {
			# It's empty — we need to add whitespace for proper formatting
			$indent = Get-ChildIndent $script:objElement
			$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$indent")
			$script:childObjectsEl.AppendChild($closeWs) | Out-Null
		}
		return
	}
	# No ChildObjects at all — create one after Properties
	$indent = Get-ChildIndent $script:objElement
	$coXml = "`r`n$indent<ChildObjects>`r`n$indent</ChildObjects>"
	# Insert after Properties
	$refNode = $null
	$foundProps = $false
	foreach ($child in $script:objElement.ChildNodes) {
		if ($child.NodeType -eq 'Element' -and $child.LocalName -eq "Properties") {
			$foundProps = $true
			continue
		}
		if ($foundProps -and $child.NodeType -eq 'Element') {
			$refNode = $child
			break
		}
	}

	$coEl = $script:xmlDoc.CreateElement("ChildObjects", $script:mdNs)
	$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$indent")
	$coEl.AppendChild($closeWs) | Out-Null

	$wsB = $script:xmlDoc.CreateWhitespace("`r`n$indent")
	if ($refNode) {
		$script:objElement.InsertBefore($wsB, $refNode) | Out-Null
		$script:objElement.InsertBefore($coEl, $wsB) | Out-Null
	} else {
		# After last child
		$trailing = $script:objElement.LastChild
		if ($trailing -and ($trailing.NodeType -eq 'Whitespace' -or $trailing.NodeType -eq 'SignificantWhitespace')) {
			$script:objElement.InsertBefore($wsB, $trailing) | Out-Null
			$script:objElement.InsertBefore($coEl, $trailing) | Out-Null
		} else {
			$script:objElement.AppendChild($wsB) | Out-Null
			$script:objElement.AppendChild($coEl) | Out-Null
		}
	}
	$script:childObjectsEl = $coEl
}

function Collapse-ChildObjectsIfEmpty {
	if (-not $script:childObjectsEl) { return }
	$hasElements = $false
	foreach ($ch in $script:childObjectsEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $hasElements = $true; break }
	}
	if (-not $hasElements) {
		# Remove all whitespace children
		while ($script:childObjectsEl.HasChildNodes) {
			$script:childObjectsEl.RemoveChild($script:childObjectsEl.FirstChild) | Out-Null
		}
		# XmlDocument помнит, что у узла были дети, и пишет <ChildObjects></ChildObjects>.
		# Платформа и py-порт дают <ChildObjects/> — сбрасываем флаг явно.
		$script:childObjectsEl.IsEmpty = $true
	}
}

# ============================================================
# Section 6: Fragment builders
# ============================================================

# Флаг nonneg — то же, что хвост ,nonneg у числового типа; к нечисловому типу не применяется.
function Add-NonnegFlag {
	param([string]$typeStr, $flags)
	if (-not $typeStr -or -not (@($flags) -contains 'nonneg')) { return $typeStr }
	$prim = Parse-PrimitiveType (Resolve-TypeStr $typeStr) 10 0 10
	if ($prim -and $prim.Kind -eq 'Number') { return "Number($($prim.Digits),$($prim.Fraction),nonneg)" }
	return $typeStr
}

function Parse-AttributeShorthand {
	param($val)

	if ($val -is [string]) {
		$str = "$val"
		$parsed = @{
			name = ""; type = ""; synonym = ""; comment = ""
			flags = @(); fillChecking = ""; indexing = ""
			after = ""; before = ""
		}
		# Extract positional markers: >> after Name, << before Name
		if ($str -match '\s*>>\s*after\s+(\S+)\s*$') {
			$parsed.after = $Matches[1]
			$str = ($str -replace '\s*>>\s*after\s+\S+\s*$', '').Trim()
		} elseif ($str -match '\s*<<\s*before\s+(\S+)\s*$') {
			$parsed.before = $Matches[1]
			$str = ($str -replace '\s*<<\s*before\s+\S+\s*$', '').Trim()
		}
		# Split by | for flags
		$parts = $str -split '\|', 2
		$mainPart = $parts[0].Trim()
		if ($parts.Count -gt 1) {
			$flagStr = $parts[1].Trim()
			$parsed.flags = @($flagStr -split ',' | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ })
		}
		# Split by : for name and type
		$colonParts = $mainPart -split ':', 2
		$parsed.name = $colonParts[0].Trim()
		if ($colonParts.Count -gt 1) {
			$parsed.type = $colonParts[1].Trim()
		}
		$parsed.type = Add-NonnegFlag $parsed.type $parsed.flags
		$parsed.synonym = Split-CamelCase $parsed.name
		return $parsed
	}

	# Object form
	$name = "$($val.name)"
	$result = @{
		name        = $name
		type        = if ($val.type -is [array]) { ($val.type | ForEach-Object { "$_" }) -join ' + ' } elseif ($val.type) { "$($val.type)" } else { "" }
		synonym     = if ($val.synonym) { "$($val.synonym)" } else { Split-CamelCase $name }
		comment     = if ($val.comment) { "$($val.comment)" } else { "" }
		flags       = @(if ($val.flags) { $val.flags } else { @() })
		fillChecking = if ($val.fillChecking) { "$($val.fillChecking)" } else { "" }
		indexing    = if ($val.indexing) { "$($val.indexing)" } else { "" }
		after       = if ($val.after) { "$($val.after)" } else { "" }
		before      = if ($val.before) { "$($val.before)" } else { "" }
		# Поле таблицы внешнего источника (контекст eds-field).
		nameInDataSource = if ($val.nameInDataSource) { "$($val.nameInDataSource)" } else { "" }
		readOnly    = if ((Get-DslBool $val @('readOnly') $false)) { $true } else { $false }
		allowNull   = if ((Get-DslBool $val @('allowNull') $false)) { $true } else { $false }
	}
	# Map flags to properties
	$result.type = Add-NonnegFlag $result.type $result.flags
	if ($result.flags -contains "req" -and -not $result.fillChecking) {
		$result.fillChecking = "ShowError"
	}
	if ($result.flags -contains "index" -and -not $result.indexing) {
		$result.indexing = "Index"
	}
	if ($result.flags -contains "indexadditional" -and -not $result.indexing) {
		$result.indexing = "IndexWithAdditionalOrder"
	}
	return $result
}

function Parse-EnumValueShorthand {
	param($val)
	if ($val -is [string]) {
		$name = "$val"
		return @{
			name    = $name
			synonym = Split-CamelCase $name
			comment = ""
			after   = ""; before = ""
		}
	}
	$name = "$($val.name)"
	return @{
		name    = $name
		synonym = if ($val.synonym) { "$($val.synonym)" } else { Split-CamelCase $name }
		comment = if ($val.comment) { "$($val.comment)" } else { "" }
		after   = if ($val.after) { "$($val.after)" } else { "" }
		before  = if ($val.before) { "$($val.before)" } else { "" }
	}
}

# Determine attribute context from object type
function Get-AttributeContext {
	switch ($script:objType) {
		"Catalog" { return "catalog" }
		"Table" { return "eds-field" }
		"Document" { return "document" }
		{ $_ -in @("InformationRegister","AccumulationRegister","AccountingRegister","CalculationRegister") } { return "register" }
		{ $_ -in @("DataProcessor","Report","ExternalDataProcessor","ExternalReport") } { return "processor" }
		default { return "object" }
	}
}

$script:reservedAttrNames = @{
	"Ref"="Ссылка"; "DeletionMark"="ПометкаУдаления"; "Code"="Код"; "Description"="Наименование"
	"Date"="Дата"; "Number"="Номер"; "Posted"="Проведен"; "Parent"="Родитель"; "Owner"="Владелец"
	"IsFolder"="ЭтоГруппа"; "Predefined"="Предопределенный"; "PredefinedDataName"="ИмяПредопределенныхДанных"
	"Recorder"="Регистратор"; "Period"="Период"; "LineNumber"="НомерСтроки"; "Active"="Активность"
	"Order"="Порядок"; "Type"="Тип"; "OffBalance"="Забалансовый"
	"Started"="Стартован"; "Completed"="Завершен"; "HeadTask"="ВедущаяЗадача"
	"Executed"="Выполнена"; "RoutePoint"="ТочкаМаршрута"; "BusinessProcess"="БизнесПроцесс"
	"ThisNode"="ЭтотУзел"; "SentNo"="НомерОтправленного"; "ReceivedNo"="НомерПринятого"
	"CalculationType"="ВидРасчета"; "RegistrationPeriod"="ПериодРегистрации"; "ReversingEntry"="СторноЗапись"
	"Account"="Счет"; "ValueType"="ТипЗначения"; "ActionPeriodIsBasic"="ПериодДействияБазовый"
}

# Имена стандартных команд вида — англ. и рус., в нижнем регистре: команда объекта с таким именем
# не загрузится («Имя команды не может совпадать с именем стандартной команды»; регистр не важен, от
# UseStandardCommands не зависит — замер 8.3.24/8.3.27). Вида нет в карте — ограничения нет
# (перечисление, план обмена; критерий отбора и таблица внешнего источника не замерены).
function Get-ReservedCommandNames {
	$openList = @("openlist", "открытьсписок")
	$create = @("create", "создать")
	$folder = @("createfolder", "создатьгруппу")
	$byValue = @("openbyvalue", "открытьпозначению")
	$basedOn = @("createbasedon", "создатьнаосновании")
	return @{
		"Catalog"                    = $openList + $create + $folder + $byValue + $basedOn
		"ChartOfCharacteristicTypes" = $openList + $create + $folder + $basedOn
		"Task"                       = $openList + $create + $byValue + $basedOn
		"Document"                   = $openList + $create + $basedOn
		"BusinessProcess"            = $openList + $create + $basedOn
		"ChartOfAccounts"            = $openList + $create + $basedOn
		"ChartOfCalculationTypes"    = $openList + $create + $basedOn
		"InformationRegister"        = $openList + $create + $byValue
		"AccumulationRegister"       = $openList
		"AccountingRegister"         = $openList
		"CalculationRegister"        = $openList
		"DocumentJournal"            = $openList
		"DataProcessor"              = @("open", "открыть")
		"Report"                     = @("open", "открыть")
	}
}

# Стандартные реквизиты по типу объекта (ключи из reservedAttrNames). Имя реквизита, совпадающее
# с ними (англ. ИЛИ рус.), платформа не позволит — жёсткий отказ. Контексты вне карты → предупреждение.
$script:reservedByContext = @{
	"catalog"  = @("Ref","DeletionMark","Predefined","PredefinedDataName","Code","Description","Owner","Parent","IsFolder")
	"document" = @("Ref","DeletionMark","Date","Number","Posted")
}

function Build-AttributeFragment {
	param($parsed, [string]$context, [string]$indent, [string]$elemTag = "Attribute")

	if (-not $context) { $context = Get-AttributeContext }

	# Check reserved attribute names (типозависимо: catalog/document — жёсткий отказ; прочее — предупреждение)
	$attrName = $parsed.name
	$ctxReserved = $script:reservedByContext[$context]
	if ($ctxReserved) {
		foreach ($en in $ctxReserved) {
			$ru = $script:reservedAttrNames[$en]
			if (($attrName -ieq $en) -or ($ru -and $attrName -ieq $ru)) {
				Write-Error "Имя реквизита '$attrName' зарезервировано стандартным реквизитом ($en/$ru) объекта '$context'. Выберите другое имя."
				exit 1
			}
		}
	} elseif ($context -notin @("tabular", "processor-tabular", "eds-field") -and
		($script:reservedAttrNames.ContainsKey($attrName) -or ($script:reservedAttrNames.Values -contains $attrName))) {
		Write-Warning "Attribute '$attrName' conflicts with a standard attribute name. This may cause errors when loading into 1C."
	}

	$uuid = New-Guid-String
	$sb = New-Object System.Text.StringBuilder

	$sb.AppendLine("$indent<$elemTag uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $parsed.name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $parsed.synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null

	# Type
	$typeStr = $parsed.type
	if ($typeStr) {
		$sb.AppendLine($(Build-ValueTypeXml "$indent`t`t" $typeStr)) | Out-Null
	} else {
		$sb.AppendLine("$indent`t`t<Type>") | Out-Null
		$sb.AppendLine("$indent`t`t`t<v8:Type>xs:string</v8:Type>") | Out-Null
		$sb.AppendLine("$indent`t`t</Type>") | Out-Null
	}

	$sb.AppendLine("$indent`t`t<PasswordMode>false</PasswordMode>") | Out-Null
	$sb.AppendLine("$indent`t`t<Format/>") | Out-Null
	$sb.AppendLine("$indent`t`t<EditFormat/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MarkNegatives>false</MarkNegatives>") | Out-Null
	$sb.AppendLine("$indent`t`t<Mask/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MultiLine>false</MultiLine>") | Out-Null
	$sb.AppendLine("$indent`t`t<ExtendedEdit>false</ExtendedEdit>") | Out-Null
	$sb.AppendLine("$indent`t`t<MinValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MaxValue xsi:nil=`"true`"/>") | Out-Null

	# FillFromFillingValue/FillValue — not for register, tabular (config TS), or processor (non-stored top-level)
	if ($context -notin @("register", "tabular", "processor")) {
		$sb.AppendLine("$indent`t`t<FillFromFillingValue>false</FillFromFillingValue>") | Out-Null
		$sb.AppendLine($(Build-FillValueXml "$indent`t`t" $typeStr)) | Out-Null
	}

	# FillChecking
	$fillChecking = "DontCheck"
	if ($parsed.flags -contains "req") { $fillChecking = "ShowError" }
	if ($parsed.fillChecking) { $fillChecking = Normalize-EnumValue "FillChecking" $parsed.fillChecking }
	$sb.AppendLine("$indent`t`t<FillChecking>$fillChecking</FillChecking>") | Out-Null

	# Поле внешнего источника (eds-field) не имеет ChoiceFoldersAndItems и LinkByType, а ChoiceForm
	# у него стоит ПОСЛЕ ChoiceHistoryOnInput — порядок снят с выгрузки платформы.
	if ($context -ne "eds-field") {
		$sb.AppendLine("$indent`t`t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>") | Out-Null
	}
	$sb.AppendLine("$indent`t`t<ChoiceParameterLinks/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceParameters/>") | Out-Null
	$sb.AppendLine("$indent`t`t<QuickChoice>Auto</QuickChoice>") | Out-Null
	$sb.AppendLine("$indent`t`t<CreateOnInput>Auto</CreateOnInput>") | Out-Null
	if ($context -ne "eds-field") {
		$sb.AppendLine("$indent`t`t<ChoiceForm/>") | Out-Null
		$sb.AppendLine("$indent`t`t<LinkByType/>") | Out-Null
	}
	$sb.AppendLine("$indent`t`t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>") | Out-Null

	if ($context -eq "eds-field") {
		$sb.AppendLine("$indent`t`t<ChoiceForm/>") | Out-Null
		$nids = if ($parsed.nameInDataSource) { "$($parsed.nameInDataSource)" } else { $parsed.name }
		$sb.AppendLine("$indent`t`t<NameInDataSource>$(Esc-XmlText $nids)</NameInDataSource>") | Out-Null
		$ro = if ((Get-DslBool $parsed @('readOnly') $false) -or $parsed.flags -contains "readonly") { "true" } else { "false" }
		$sb.AppendLine("$indent`t`t<ReadOnly>$ro</ReadOnly>") | Out-Null
		$an = if ((Get-DslBool $parsed @('allowNull') $false) -or $parsed.flags -contains "nullable") { "true" } else { "false" }
		$sb.AppendLine("$indent`t`t<AllowNull>$an</AllowNull>") | Out-Null
	}

	# Use — catalog only
	if ($context -eq "catalog") {
		$sb.AppendLine("$indent`t`t<Use>ForItem</Use>") | Out-Null
	}

	# Indexing/FullTextSearch/DataHistory — not for non-stored objects (processor, processor-tabular)
	# Поля внешнего источника: индексами чужой таблицы 1С не владеет.
	if ($context -notin @("processor", "processor-tabular", "eds-field")) {
		$indexing = "DontIndex"
		if ($parsed.flags -contains "index") { $indexing = "Index" }
		if ($parsed.flags -contains "indexadditional") { $indexing = "IndexWithAdditionalOrder" }
		if ($parsed.indexing) { $indexing = Normalize-EnumValue "Indexing" $parsed.indexing }
		$sb.AppendLine("$indent`t`t<Indexing>$indexing</Indexing>") | Out-Null

		$sb.AppendLine("$indent`t`t<FullTextSearch>Use</FullTextSearch>") | Out-Null
		$sb.AppendLine("$indent`t`t<DataHistory>Use</DataHistory>") | Out-Null
	}

	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</$elemTag>") | Out-Null
	return $sb.ToString()
}

function Build-TabularSectionFragment {
	param($tsDef, [string]$indent)

	$tsName = "$($tsDef.name)"
	$tsSynonym = if ($tsDef.synonym) { "$($tsDef.synonym)" } else { Split-CamelCase $tsName }
	$uuid = New-Guid-String
	$objType = $script:objType
	$objName = $script:objName

	$typePrefix = "${objType}TabularSection"
	$rowPrefix = "${objType}TabularSectionRow"

	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("$indent<TabularSection uuid=`"$uuid`">") | Out-Null

	# InternalInfo
	$sb.AppendLine("$indent`t<InternalInfo>") | Out-Null
	$sb.AppendLine("$indent`t`t<xr:GeneratedType name=`"$typePrefix.$objName.$tsName`" category=`"TabularSection`">") | Out-Null
	$sb.AppendLine("$indent`t`t`t<xr:TypeId>$(New-Guid-String)</xr:TypeId>") | Out-Null
	$sb.AppendLine("$indent`t`t`t<xr:ValueId>$(New-Guid-String)</xr:ValueId>") | Out-Null
	$sb.AppendLine("$indent`t`t</xr:GeneratedType>") | Out-Null
	$sb.AppendLine("$indent`t`t<xr:GeneratedType name=`"$rowPrefix.$objName.$tsName`" category=`"TabularSectionRow`">") | Out-Null
	$sb.AppendLine("$indent`t`t`t<xr:TypeId>$(New-Guid-String)</xr:TypeId>") | Out-Null
	$sb.AppendLine("$indent`t`t`t<xr:ValueId>$(New-Guid-String)</xr:ValueId>") | Out-Null
	$sb.AppendLine("$indent`t`t</xr:GeneratedType>") | Out-Null
	$sb.AppendLine("$indent`t</InternalInfo>") | Out-Null

	# Properties
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $tsName)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $tsSynonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t<FillChecking>DontCheck</FillChecking>") | Out-Null

	# StandardAttributes (LineNumber)
	$sb.AppendLine("$indent`t`t<StandardAttributes>") | Out-Null
	$sb.AppendLine("$indent`t`t`t<xr:StandardAttribute name=`"LineNumber`">") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:LinkByType/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:FillChecking>DontCheck</xr:FillChecking>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:MultiLine>false</xr:MultiLine>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:FillFromFillingValue>false</xr:FillFromFillingValue>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:CreateOnInput>Auto</xr:CreateOnInput>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:MaxValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ExtendedEdit>false</xr:ExtendedEdit>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:Format/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ChoiceForm/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:QuickChoice>Auto</xr:QuickChoice>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ChoiceHistoryOnInput>Auto</xr:ChoiceHistoryOnInput>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:EditFormat/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:PasswordMode>false</xr:PasswordMode>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:DataHistory>Use</xr:DataHistory>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:MarkNegatives>false</xr:MarkNegatives>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:MinValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:Synonym/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:Comment/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:FullTextSearch>Use</xr:FullTextSearch>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ChoiceParameterLinks/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:FillValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:Mask/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t`t<xr:ChoiceParameters/>") | Out-Null
	$sb.AppendLine("$indent`t`t`t</xr:StandardAttribute>") | Out-Null
	$sb.AppendLine("$indent`t`t</StandardAttributes>") | Out-Null

	# Use — catalog only
	if ($objType -eq "Catalog") {
		$sb.AppendLine("$indent`t`t<Use>ForItem</Use>") | Out-Null
	}

	$sb.AppendLine("$indent`t</Properties>") | Out-Null

	# ChildObjects with attrs
	$columns = @()
	if ($tsDef.attrs) { $columns = @($tsDef.attrs) }
	elseif ($tsDef.attributes) { $columns = @($tsDef.attributes) }
	elseif ($tsDef.реквизиты) { $columns = @($tsDef.реквизиты) }

	$tsAttrContext = if ($script:objType -in @("DataProcessor","Report","ExternalDataProcessor","ExternalReport")) { "processor-tabular" } else { "tabular" }
	if ($columns.Count -gt 0) {
		$sb.AppendLine("$indent`t<ChildObjects>") | Out-Null
		foreach ($col in $columns) {
			$colParsed = Parse-AttributeShorthand $col
			$sb.AppendLine($(Build-AttributeFragment $colParsed $tsAttrContext "$indent`t`t")) | Out-Null
		}
		$sb.AppendLine("$indent`t</ChildObjects>") | Out-Null
	} else {
		$sb.AppendLine("$indent`t<ChildObjects/>") | Out-Null
	}

	$sb.Append("$indent</TabularSection>") | Out-Null
	return $sb.ToString()
}

function Build-DimensionFragment {
	param($parsed, [string]$registerType, [string]$indent)

	if (-not $registerType) { $registerType = $script:objType }
	$uuid = New-Guid-String
	$sb = New-Object System.Text.StringBuilder

	$sb.AppendLine("$indent<Dimension uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $parsed.name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $parsed.synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null

	$typeStr = $parsed.type
	if ($typeStr) {
		$sb.AppendLine($(Build-ValueTypeXml "$indent`t`t" $typeStr)) | Out-Null
	} else {
		$sb.AppendLine("$indent`t`t<Type>") | Out-Null
		$sb.AppendLine("$indent`t`t`t<v8:Type>xs:string</v8:Type>") | Out-Null
		$sb.AppendLine("$indent`t`t</Type>") | Out-Null
	}

	$sb.AppendLine("$indent`t`t<PasswordMode>false</PasswordMode>") | Out-Null
	$sb.AppendLine("$indent`t`t<Format/>") | Out-Null
	$sb.AppendLine("$indent`t`t<EditFormat/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MarkNegatives>false</MarkNegatives>") | Out-Null
	$sb.AppendLine("$indent`t`t<Mask/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MultiLine>false</MultiLine>") | Out-Null
	$sb.AppendLine("$indent`t`t<ExtendedEdit>false</ExtendedEdit>") | Out-Null
	$sb.AppendLine("$indent`t`t<MinValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MaxValue xsi:nil=`"true`"/>") | Out-Null

	# InformationRegister: FillFromFillingValue, FillValue
	if ($registerType -eq "InformationRegister") {
		$fillFrom = if ($parsed.flags -contains "master") { "true" } else { "false" }
		$sb.AppendLine("$indent`t`t<FillFromFillingValue>$fillFrom</FillFromFillingValue>") | Out-Null
		$sb.AppendLine("$indent`t`t<FillValue xsi:nil=`"true`"/>") | Out-Null
	}

	$fillChecking = "DontCheck"
	if ($parsed.flags -contains "req") { $fillChecking = "ShowError" }
	$sb.AppendLine("$indent`t`t<FillChecking>$fillChecking</FillChecking>") | Out-Null

	$sb.AppendLine("$indent`t`t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceParameterLinks/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceParameters/>") | Out-Null
	$sb.AppendLine("$indent`t`t<QuickChoice>Auto</QuickChoice>") | Out-Null
	$sb.AppendLine("$indent`t`t<CreateOnInput>Auto</CreateOnInput>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceForm/>") | Out-Null
	$sb.AppendLine("$indent`t`t<LinkByType/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>") | Out-Null

	# InformationRegister: Master, MainFilter, DenyIncompleteValues
	if ($registerType -eq "InformationRegister") {
		$master = if ($parsed.flags -contains "master") { "true" } else { "false" }
		$mainFilter = if ($parsed.flags -contains "mainfilter") { "true" } else { "false" }
		$denyIncomplete = if ($parsed.flags -contains "denyincomplete") { "true" } else { "false" }
		$sb.AppendLine("$indent`t`t<Master>$master</Master>") | Out-Null
		$sb.AppendLine("$indent`t`t<MainFilter>$mainFilter</MainFilter>") | Out-Null
		$sb.AppendLine("$indent`t`t<DenyIncompleteValues>$denyIncomplete</DenyIncompleteValues>") | Out-Null
	}

	# AccumulationRegister: DenyIncompleteValues
	if ($registerType -eq "AccumulationRegister") {
		$denyIncomplete = if ($parsed.flags -contains "denyincomplete") { "true" } else { "false" }
		$sb.AppendLine("$indent`t`t<DenyIncompleteValues>$denyIncomplete</DenyIncompleteValues>") | Out-Null
	}

	$indexing = "DontIndex"
	if ($parsed.flags -contains "index") { $indexing = "Index" }
	$sb.AppendLine("$indent`t`t<Indexing>$indexing</Indexing>") | Out-Null

	$sb.AppendLine("$indent`t`t<FullTextSearch>Use</FullTextSearch>") | Out-Null

	# AccumulationRegister: UseInTotals
	if ($registerType -eq "AccumulationRegister") {
		$useInTotals = if ($parsed.flags -contains "nouseintotals") { "false" } else { "true" }
		$sb.AppendLine("$indent`t`t<UseInTotals>$useInTotals</UseInTotals>") | Out-Null
	}

	# InformationRegister: DataHistory
	if ($registerType -eq "InformationRegister") {
		$sb.AppendLine("$indent`t`t<DataHistory>Use</DataHistory>") | Out-Null
	}

	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</Dimension>") | Out-Null
	return $sb.ToString()
}

function Build-ResourceFragment {
	param($parsed, [string]$registerType, [string]$indent)

	if (-not $registerType) { $registerType = $script:objType }
	$uuid = New-Guid-String
	$sb = New-Object System.Text.StringBuilder

	$sb.AppendLine("$indent<Resource uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $parsed.name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $parsed.synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null

	$typeStr = $parsed.type
	if ($typeStr) {
		$sb.AppendLine($(Build-ValueTypeXml "$indent`t`t" $typeStr)) | Out-Null
	} else {
		# Default: Number(15,2)
		$sb.AppendLine("$indent`t`t<Type>") | Out-Null
		$sb.AppendLine("$indent`t`t`t<v8:Type>xs:decimal</v8:Type>") | Out-Null
		$sb.AppendLine("$indent`t`t`t<v8:NumberQualifiers>") | Out-Null
		$sb.AppendLine("$indent`t`t`t`t<v8:Digits>15</v8:Digits>") | Out-Null
		$sb.AppendLine("$indent`t`t`t`t<v8:FractionDigits>2</v8:FractionDigits>") | Out-Null
		$sb.AppendLine("$indent`t`t`t`t<v8:AllowedSign>Any</v8:AllowedSign>") | Out-Null
		$sb.AppendLine("$indent`t`t`t</v8:NumberQualifiers>") | Out-Null
		$sb.AppendLine("$indent`t`t</Type>") | Out-Null
	}

	$sb.AppendLine("$indent`t`t<PasswordMode>false</PasswordMode>") | Out-Null
	$sb.AppendLine("$indent`t`t<Format/>") | Out-Null
	$sb.AppendLine("$indent`t`t<EditFormat/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MarkNegatives>false</MarkNegatives>") | Out-Null
	$sb.AppendLine("$indent`t`t<Mask/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MultiLine>false</MultiLine>") | Out-Null
	$sb.AppendLine("$indent`t`t<ExtendedEdit>false</ExtendedEdit>") | Out-Null
	$sb.AppendLine("$indent`t`t<MinValue xsi:nil=`"true`"/>") | Out-Null
	$sb.AppendLine("$indent`t`t<MaxValue xsi:nil=`"true`"/>") | Out-Null

	# InformationRegister: FillFromFillingValue, FillValue
	if ($registerType -eq "InformationRegister") {
		$sb.AppendLine("$indent`t`t<FillFromFillingValue>false</FillFromFillingValue>") | Out-Null
		$sb.AppendLine("$indent`t`t<FillValue xsi:nil=`"true`"/>") | Out-Null
	}

	$fillChecking = "DontCheck"
	if ($parsed.flags -contains "req") { $fillChecking = "ShowError" }
	$sb.AppendLine("$indent`t`t<FillChecking>$fillChecking</FillChecking>") | Out-Null

	$sb.AppendLine("$indent`t`t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceParameterLinks/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceParameters/>") | Out-Null
	$sb.AppendLine("$indent`t`t<QuickChoice>Auto</QuickChoice>") | Out-Null
	$sb.AppendLine("$indent`t`t<CreateOnInput>Auto</CreateOnInput>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceForm/>") | Out-Null
	$sb.AppendLine("$indent`t`t<LinkByType/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>") | Out-Null

	# InformationRegister: Indexing, FullTextSearch, DataHistory
	if ($registerType -eq "InformationRegister") {
		$sb.AppendLine("$indent`t`t<Indexing>DontIndex</Indexing>") | Out-Null
		$sb.AppendLine("$indent`t`t<FullTextSearch>Use</FullTextSearch>") | Out-Null
		$sb.AppendLine("$indent`t`t<DataHistory>Use</DataHistory>") | Out-Null
	}

	# AccumulationRegister: FullTextSearch
	if ($registerType -eq "AccumulationRegister") {
		$sb.AppendLine("$indent`t`t<FullTextSearch>Use</FullTextSearch>") | Out-Null
	}

	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</Resource>") | Out-Null
	return $sb.ToString()
}

function Build-EnumValueFragment {
	param($parsed, [string]$indent)

	$uuid = New-Guid-String
	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("$indent<EnumValue uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $parsed.name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $parsed.synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null
	# Цвет значения — свойство формата 2.21 (8.5). Без него добавленное значение
	# отличалось бы от соседних, написанных платформой.
	if ($script:isFormat221) { $sb.AppendLine("$indent`t`t<Color>auto</Color>") | Out-Null }
	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</EnumValue>") | Out-Null
	return $sb.ToString()
}

function Build-ColumnFragment {
	param($colDef, [string]$indent)

	$uuid = New-Guid-String
	$name = ""
	$synonym = ""
	$indexing = "DontIndex"
	$references = @()

	if ($colDef -is [string]) {
		$name = "$colDef"
		$synonym = Split-CamelCase $name
	} else {
		$name = "$($colDef.name)"
		$synonym = if ($colDef.synonym) { "$($colDef.synonym)" } else { Split-CamelCase $name }
		if ($colDef.indexing) { $indexing = "$($colDef.indexing)" }
		if ($colDef.references) { $references = @($colDef.references) }
	}

	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("$indent<Column uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null
	$sb.AppendLine("$indent`t`t<Indexing>$indexing</Indexing>") | Out-Null
	if ($references.Count -gt 0) {
		$sb.AppendLine("$indent`t`t<References>") | Out-Null
		foreach ($ref in $references) {
			$sb.AppendLine("$indent`t`t`t<xr:Item xsi:type=`"xr:MDObjectRef`">$(Esc-XmlText (Normalize-MDObjectRef "$ref"))</xr:Item>") | Out-Null
		}
		$sb.AppendLine("$indent`t`t</References>") | Out-Null
	} else {
		$sb.AppendLine("$indent`t`t<References/>") | Out-Null
	}
	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</Column>") | Out-Null
	return $sb.ToString()
}

function Build-CommandFragment {
	param([string]$name, [string]$indent)
	# Команда объекта описывается целиком внутри ChildObjects (отдельного файла у неё нет).
	# Порядок свойств платформенный — переставлять нельзя.
	$uuid = New-Guid-String
	$synonym = Split-CamelCase $name
	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("$indent<Command uuid=`"$uuid`">") | Out-Null
	$sb.AppendLine("$indent`t<Properties>") | Out-Null
	$sb.AppendLine("$indent`t`t<Name>$(Esc-XmlText $name)</Name>") | Out-Null
	$sb.AppendLine($(Build-MLTextXml "$indent`t`t" "Synonym" $synonym)) | Out-Null
	$sb.AppendLine("$indent`t`t<Comment/>") | Out-Null
	$sb.AppendLine("$indent`t`t<Group>FormNavigationPanelGoTo</Group>") | Out-Null
	$sb.AppendLine("$indent`t`t<CommandParameterType/>") | Out-Null
	$sb.AppendLine("$indent`t`t<ParameterUseMode>Single</ParameterUseMode>") | Out-Null
	$sb.AppendLine("$indent`t`t<ModifiesData>false</ModifiesData>") | Out-Null
	$sb.AppendLine("$indent`t`t<Representation>Auto</Representation>") | Out-Null
	$sb.AppendLine("$indent`t`t<ToolTip/>") | Out-Null
	$sb.AppendLine("$indent`t`t<Picture/>") | Out-Null
	$sb.AppendLine("$indent`t`t<Shortcut/>") | Out-Null
	$sb.AppendLine("$indent`t`t<OnMainServerUnavalableBehavior>Auto</OnMainServerUnavalableBehavior>") | Out-Null
	$sb.AppendLine("$indent`t</Properties>") | Out-Null
	$sb.Append("$indent</Command>") | Out-Null
	return $sb.ToString()
}

# ============================================================
# Section 7: Name uniqueness check
# ============================================================

function Get-AllChildNames {
	$names = @{}
	if (-not $script:childObjectsEl) { return $names }
	foreach ($child in $script:childObjectsEl.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		$propsEl = $null
		foreach ($gc in $child.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Properties") {
				$propsEl = $gc; break
			}
		}
		# Часть детей регистрируется голым текстом, без <Properties>: <Table>Имя</Table>,
		# <Form>Имя</Form>, <Template>Имя</Template>. Пропуская их, проверка «уже существует»
		# становилась мёртвой — повторное добавление давало второй такой же узел.
		if (-not $propsEl) {
			$n = $child.InnerText.Trim()
			if ($n) { $names[$n] = $child.LocalName }
			continue
		}
		foreach ($gc in $propsEl.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Name") {
				$n = $gc.InnerText.Trim()
				if ($n) { $names[$n] = $child.LocalName }
				break
			}
		}
		# Also check ChildObjects of TabularSections for nested names
		if ($child.LocalName -eq "TabularSection") {
			foreach ($tsCh in $child.ChildNodes) {
				if ($tsCh.NodeType -eq 'Element' -and $tsCh.LocalName -eq "ChildObjects") {
					foreach ($tsChild in $tsCh.ChildNodes) {
						if ($tsChild.NodeType -ne 'Element') { continue }
						$tsProps = $null
						foreach ($gc in $tsChild.ChildNodes) {
							if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Properties") {
								$tsProps = $gc; break
							}
						}
						if ($tsProps) {
							foreach ($gc in $tsProps.ChildNodes) {
								if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Name") {
									# TS attr names don't conflict with top-level
									break
								}
							}
						}
					}
				}
			}
		}
	}
	return $names
}

# ============================================================
# Section 8: Context and allowed child types
# ============================================================

$script:validChildTypes = @{
	"Catalog"                    = @("attributes","tabularSections","forms","templates","commands")
	"Document"                   = @("attributes","tabularSections","forms","templates","commands")
	"ExchangePlan"               = @("attributes","tabularSections","forms","templates","commands")
	"ChartOfAccounts"            = @("attributes","tabularSections","forms","templates","commands")
	"ChartOfCharacteristicTypes" = @("attributes","tabularSections","forms","templates","commands")
	"ChartOfCalculationTypes"    = @("attributes","tabularSections","forms","templates","commands")
	"BusinessProcess"            = @("attributes","tabularSections","forms","templates","commands")
	"Task"                       = @("attributes","tabularSections","forms","templates","commands")
	"Report"                     = @("attributes","tabularSections","forms","templates","commands")
	"DataProcessor"              = @("attributes","tabularSections","forms","templates","commands")
	# Внешняя обработка/отчёт: команд объекта нет — платформа выбрасывает их при сборке.
	"ExternalDataProcessor"      = @("attributes","tabularSections","forms","templates")
	"ExternalReport"             = @("attributes","tabularSections","forms","templates")
	"Enum"                       = @("enumValues","forms","templates","commands")
	"InformationRegister"        = @("dimensions","resources","attributes","forms","templates","commands")
	"AccumulationRegister"       = @("dimensions","resources","attributes","forms","templates","commands")
	"AccountingRegister"         = @("dimensions","resources","attributes","forms","templates","commands")
	"CalculationRegister"        = @("dimensions","resources","attributes","forms","templates","commands")
	"DocumentJournal"            = @("columns","forms","templates","commands")
	"Constant"                   = @("forms")
	"ExternalDataSource"         = @("tables","functions")
	"Table"                      = @("fields","forms","templates","commands")
}

# Порядок групп в <ChildObjects> объекта по виду. Это xs:sequence <Вид>ChildObjects из MDClasses XSD,
# сверенный выгрузкой платформы: выгрузка сама ставит группы в этот порядок, так что вставка не на место
# даёт дифф при следующей выгрузке. Единого порядка нет — у документа Form стоит до TabularSection.
function Get-ObjectChildOrder {
	return @{
		"Catalog"                    = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"Document"                   = @("Attribute", "Form", "TabularSection", "Template", "Command")
		"ExchangePlan"               = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"ChartOfCharacteristicTypes" = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"ChartOfAccounts"            = @("Attribute", "TabularSection", "AccountingFlag", "ExtDimensionAccountingFlag", "Form", "Template", "Command")
		"ChartOfCalculationTypes"    = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"BusinessProcess"            = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"Task"                       = @("Attribute", "TabularSection", "Form", "Template", "AddressingAttribute", "Command")
		"DataProcessor"              = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"Report"                     = @("Attribute", "TabularSection", "Form", "Template", "Command")
		"ExternalDataProcessor"      = @("Attribute", "TabularSection", "Form", "Template")
		"ExternalReport"             = @("Attribute", "TabularSection", "Form", "Template")
		"Enum"                       = @("EnumValue", "Form", "Template", "Command")
		"InformationRegister"        = @("Resource", "Attribute", "Dimension", "Form", "Template", "Command")
		"AccumulationRegister"       = @("Resource", "Attribute", "Dimension", "Form", "Template", "Command")
		"AccountingRegister"         = @("Dimension", "Resource", "Attribute", "Form", "Template", "Command")
		"CalculationRegister"        = @("Resource", "Attribute", "Dimension", "Recalculation", "Form", "Template", "Command")
		"DocumentJournal"            = @("Column", "Form", "Template", "Command")
		"Table"                      = @("Field", "Form", "Command", "Template")
		"ExternalDataSource"         = @("Table", "Cube", "Function")
		"Cube"                       = @("DimensionTable", "Dimension", "Resource", "Form", "Command", "Template")
		"DimensionTable"             = @("Field", "Form", "Command", "Template")
		"FilterCriterion"            = @("Form", "Command")
		"SettingsStorage"            = @("Form", "Template")
		"TabularSection"             = @("Attribute")
	}
}

# Элемент <ChildObjects>, ПЕРЕД которым встаёт новый <tag>; $null — дописать в конец.
# Сразу за последним элементом своего тега, иначе перед первым элементом группы, идущей
# по канону вида позже. Вид или тег вне канона — $null, как раньше.
function Find-ChildAnchor($container, [string]$tag, [string]$objType) {
	$children = New-Object System.Collections.Generic.List[object]
	foreach ($c in $container.ChildNodes) { if ($c.NodeType -eq 'Element') { $children.Add($c) } }
	$lastIdx = -1
	for ($i = 0; $i -lt $children.Count; $i++) {
		if ($children[$i].LocalName -ceq $tag) { $lastIdx = $i }
	}
	if ($lastIdx -ge 0) {
		if ($lastIdx + 1 -lt $children.Count) { return $children[$lastIdx + 1] }
		return $null
	}
	$order = (Get-ObjectChildOrder)[$objType]
	if (-not $order) { return $null }
	$tagIdx = [array]::IndexOf([string[]]$order, $tag)
	if ($tagIdx -lt 0) { return $null }
	$later = @($order | Select-Object -Skip ($tagIdx + 1))
	foreach ($c in $children) {
		if ($later -ccontains $c.LocalName) { return $c }
	}
	return $null
}

# Map from DSL child type to XML element name
$script:childTypeToXmlTag = @{
	"attributes"      = "Attribute"
	"tabularSections" = "TabularSection"
	"dimensions"      = "Dimension"
	"resources"       = "Resource"
	"enumValues"      = "EnumValue"
	"columns"         = "Column"
	"forms"           = "Form"
	"templates"       = "Template"
	"commands"        = "Command"
	"fields"          = "Field"
	"tables"          = "Table"
	"functions"       = "Function"
}

# ============================================================
# Section 8b: Внешние источники данных — копии из meta-compile
# ============================================================
# Тела ниже скопированы из meta-compile и обязаны совпадать с ним байт в байт:
# таблица внешнего источника собирается в ОТДЕЛЬНЫЙ файл, и формат этого файла
# должен быть один и тот же, кем бы он ни был создан. Держит check-inline-drift.mjs.


# Шапка пространств имён файла таблицы внешнего источника — копия из meta-compile.
$script:xmlnsDecl = 'xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:app="http://v8.1c.ru/8.2/managed-application/core" xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config" xmlns:cmi="http://v8.1c.ru/8.2/managed-application/cmi" xmlns:ent="http://v8.1c.ru/8.1/data/enterprise" xmlns:lf="http://v8.1c.ru/8.2/managed-application/logform" xmlns:style="http://v8.1c.ru/8.1/data/ui/style" xmlns:sys="http://v8.1c.ru/8.1/data/ui/fonts/system" xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:v8ui="http://v8.1c.ru/8.1/data/ui" xmlns:web="http://v8.1c.ru/8.1/data/ui/colors/web" xmlns:win="http://v8.1c.ru/8.1/data/ui/colors/windows" xmlns:xen="http://v8.1c.ru/8.3/xcf/enums" xmlns:xpr="http://v8.1c.ru/8.3/xcf/predef" xmlns:xr="http://v8.1c.ru/8.3/xcf/readable" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'

$script:xml = New-Object System.Text.StringBuilder 32768

function X {
	param([string]$text)
	$script:xml.AppendLine($text) | Out-Null
}

function Emit-MLItems {
	param([string]$indent, $val)
	if ($val -is [System.Collections.IDictionary]) {
		foreach ($k in $val.Keys) {
			X "$indent<v8:item>"; X "$indent`t<v8:lang>$k</v8:lang>"; X "$indent`t<v8:content>$(Esc-XmlText "$($val[$k])")</v8:content>"; X "$indent</v8:item>"
		}
	} elseif ($val -is [System.Management.Automation.PSCustomObject]) {
		foreach ($p in $val.PSObject.Properties) {
			X "$indent<v8:item>"; X "$indent`t<v8:lang>$($p.Name)</v8:lang>"; X "$indent`t<v8:content>$(Esc-XmlText "$($p.Value)")</v8:content>"; X "$indent</v8:item>"
		}
	} else {
		X "$indent<v8:item>"; X "$indent`t<v8:lang>ru</v8:lang>"; X "$indent`t<v8:content>$(Esc-XmlText "$val")</v8:content>"; X "$indent</v8:item>"
	}
}

function Emit-MLText {
	param([string]$indent, [string]$tag, $text)
	# Пусто (null / пустая строка) → самозакрывающийся тег.
	if (($null -eq $text) -or (($text -is [string]) -and ($text -eq ''))) {
		X "$indent<$tag/>"
		return
	}
	X "$indent<$tag>"
	Emit-MLItems "$indent`t" $text
	X "$indent</$tag>"
}


function Emit-MDRefList {
	param([string]$indent, [string]$tag, $items)
	$arr = @(); if ($items) { $arr = @($items) }
	if ($arr.Count -gt 0) {
		X "$indent<$tag>"
		foreach ($it in $arr) { X "$indent`t<xr:Item xsi:type=`"xr:MDObjectRef`">$(Esc-XmlText (Normalize-MDObjectRef "$it"))</xr:Item>" }
		X "$indent</$tag>"
	} else {
		X "$indent<$tag/>"
	}
}

function Get-EdsTables {
	param($val)
	$tables = [ordered]@{}
	if (-not $val) { return $tables }
	function New-EdsTableEntry { param($v)
		if ($v -is [array] -or $v.GetType().Name -eq 'Object[]') {
			return @{ props = $null; fields = @($v) }
		}
		$f = if ($null -ne $v.fields) { @($v.fields) } elseif ($null -ne $v.columns) { @($v.columns) } else { @() }
		return @{ props = $v; fields = $f }
	}
	if ($val -is [array] -or $val.GetType().Name -eq 'Object[]') {
		foreach ($t in $val) { $tables["$($t.name)"] = New-EdsTableEntry $t }
	} else {
		$val.PSObject.Properties | ForEach-Object { $tables[$_.Name] = New-EdsTableEntry $_.Value }
	}
	return $tables
}

function Get-EdsFieldRef {
	param([string]$srcName, [string]$tableName, [string]$fieldName)
	if (-not $fieldName) { return "" }
	if ($fieldName -like "ExternalDataSource.*") { return $fieldName }
	return "ExternalDataSource.$srcName.Table.$tableName.Field.$fieldName"
}

function Emit-EdsFieldRefList {
	param([string]$indent, [string]$tag, $names, [string]$srcName, [string]$tableName)
	$list = @($names | Where-Object { $_ })
	if ($list.Count -eq 0) { X "$indent<$tag/>"; return }
	X "$indent<$tag>"
	foreach ($n in $list) {
		X "$indent`t<xr:Field>$(Esc-XmlText (Get-EdsFieldRef $srcName $tableName "$n"))</xr:Field>"
	}
	X "$indent</$tag>"
}

function Emit-EdsFieldRefScalar {
	param([string]$indent, [string]$tag, $name, [string]$srcName, [string]$tableName)
	if (-not $name) { X "$indent<$tag/>"; return }
	X "$indent<$tag>$(Esc-XmlText (Get-EdsFieldRef $srcName $tableName "$name"))</$tag>"
}

function Emit-EdsFunction {
	# $typeXml — уже собранный узел <Type> возвращаемого значения: его рендерит вызывающий навык
	# своим эмиттером типов. Так тело функции не зависит от того, какой это навык.
	param([string]$indent, [string]$fnName, $val, [string]$typeXml)
	$expr = ""
	$returns = ""
	$returnValue = $true
	$fnSynonym = $null
	$fnComment = ""
	if ($val -is [string]) {
		$expr = "$val"
	} else {
		$expr = if ($val.expression) { "$($val.expression)" } elseif ($val.expressionInDataSource) { "$($val.expressionInDataSource)" } else { "" }
		$returns = if ($val.returns) { "$($val.returns)" } elseif ($val.returnType) { "$($val.returnType)" } else { "" }
		if ($null -ne $val.returnValue) { $returnValue = ((Get-DslBool $val @('returnValue') $false)) }
		$fnSynonym = $val.synonym
		$fnComment = if ($val.comment) { "$($val.comment)" } else { "" }
	}
	if (-not $expr) {
		Write-Error "Функция '$fnName' внешнего источника данных: не задано выражение (ключ expression)."
		exit 1
	}
	$uuid = New-Guid-String
	X "$indent<Function uuid=`"$uuid`">"
	X "$indent`t<Properties>"
	X "$indent`t`t<Name>$(Esc-XmlText $fnName)</Name>"
	Emit-MLText "$indent`t`t" "Synonym" $fnSynonym
	if ($fnComment) { X "$indent`t`t<Comment>$(Esc-XmlText $fnComment)</Comment>" } else { X "$indent`t`t<Comment/>" }
	X "$indent`t`t<ReturnValue>$(if ($returnValue) { 'true' } else { 'false' })</ReturnValue>"
	if ($returnValue -and $typeXml) {
		X $typeXml.TrimEnd("`r", "`n")
	} else {
		X "$indent`t`t<Type/>"
	}
	X "$indent`t`t<ExpressionInDataSource>$(Esc-XmlText $expr)</ExpressionInDataSource>"
	X "$indent`t</Properties>"
	X "$indent</Function>"
}

function Emit-EdsTableProperties {
	# $charXml и $defaultFormsXml — уже собранные блоки <Characteristics> и четыре слота
	# <Default*Form>: их рендерит вызывающий навык своим эмиттером. Так тело не зависит
	# от хелперов конкретного навыка и годится для копирования (check-inline-drift).
	param([string]$indent, [string]$srcName, [string]$tableName, $t, [string]$charXml, [string]$defaultFormsXml)
	$i = $indent
	$tblSynonym = if ($t -and $null -ne $t.synonym) { $t.synonym } else { Split-CamelCase $tableName }
	X "$i<Name>$(Esc-XmlText $tableName)</Name>"
	Emit-MLText $i "Synonym" $tblSynonym
	if ($t -and $t.comment) { X "$i<Comment>$(Esc-XmlText "$($t.comment)")</Comment>" } else { X "$i<Comment/>" }

	$tableType = if ($t -and $t.tableType) { Normalize-EnumValue "TableType" "$($t.tableType)" } else { "Table" }
	X "$i<TableType>$tableType</TableType>"
	# Имя в источнике по умолчанию равно имени объекта — так поступает и платформа.
	$nids = if ($t -and $t.nameInDataSource) { "$($t.nameInDataSource)" } elseif ($tableType -eq "Expression") { "" } else { $tableName }
	if ($nids) { X "$i<NameInDataSource>$(Esc-XmlText $nids)</NameInDataSource>" } else { X "$i<NameInDataSource/>" }
	$expr = if ($t -and $t.expressionInDataSource) { "$($t.expressionInDataSource)" } elseif ($t -and $t.expression) { "$($t.expression)" } else { "" }
	if ($expr) { X "$i<ExpressionInDataSource>$(Esc-XmlText $expr)</ExpressionInDataSource>" } else { X "$i<ExpressionInDataSource/>" }
	$dataType = if ($t -and $t.tableDataType) { Normalize-EnumValue "TableDataType" "$($t.tableDataType)" } else { "NonobjectData" }
	X "$i<TableDataType>$dataType</TableDataType>"

	Emit-EdsFieldRefList $i "KeyFields" $(if ($t) { $t.keyFields } else { $null }) $srcName $tableName
	Emit-EdsFieldRefScalar $i "PresentationField" $(if ($t) { $t.presentationField } else { $null }) $srcName $tableName
	Emit-EdsFieldRefScalar $i "ParentField" $(if ($t) { $t.parentField } else { $null }) $srcName $tableName
	# Признака незаполненного родителя отдельным узлом нет: NULL против «Заданного значения»
	# различаются формой самого значения (xsi:nil против типизированного).
	# ВАЖНО: платформа при загрузке XML сбрасывает заданное значение в пустую строку — проверено
	# на её собственной выгрузке. Задать его можно только интерактивно, поэтому дефолт у таблицы
	# с полем родителя — пустая строка (как после загрузки), а без него — nil.
	if ($t -and $t.parentField) { X "$i<UnfilledParentValue xsi:type=`"xs:string`"/>" }
	else { X "$i<UnfilledParentValue xsi:nil=`"true`"/>" }
	if ($charXml) { X $charXml.TrimEnd("`r", "`n") } else { X "$i<Characteristics/>" }

	X "$i<UseStandardCommands>$(if ($t -and (-not (Get-DslBool $t @('useStandardCommands') $true))) { 'false' } else { 'true' })</UseStandardCommands>"
	X "$i<QuickChoice>$(if ($t -and (Get-DslBool $t @('quickChoice') $false)) { 'true' } else { 'false' })</QuickChoice>"
	# Ввод по строке: ключа нет → выводим из поля представления (так делает платформа при загрузке).
	# Явный список, в том числе пустой, уважаем как есть — отсюда presence-aware проверка.
	$ibsGiven = ($t -and $t.PSObject -and $t.PSObject.Properties -and ($t.PSObject.Properties.Name -contains 'inputByString'))
	$ibs = if ($ibsGiven) { $t.inputByString } elseif ($t -and $t.presentationField) { @($t.presentationField) } else { $null }
	Emit-EdsFieldRefList $i "InputByString" $ibs $srcName $tableName
	X "$i<CreateOnInput>$(if ($x = Get-EnumField $t 'createOnInput' 'CreateOnInput') { $x } else { 'Auto' })</CreateOnInput>"
	X "$i<SearchStringModeOnInputByString>$(if ($x = Get-EnumField $t 'searchStringModeOnInputByString' 'SearchStringModeOnInputByString') { $x } else { 'Begin' })</SearchStringModeOnInputByString>"
	X "$i<ChoiceDataGetModeOnInputByString>$(if ($t -and $t.choiceDataGetModeOnInputByString) { Normalize-EnumValue "ChoiceDataGetModeOnInputByString" "$($t.choiceDataGetModeOnInputByString)" } else { 'Directly' })</ChoiceDataGetModeOnInputByString>"
	X "$i<ChoiceHistoryOnInput>$(if ($x = Get-EnumField $t 'choiceHistoryOnInput' 'ChoiceHistoryOnInput') { $x } else { 'Auto' })</ChoiceHistoryOnInput>"

	# Пустая строка — четыре слота всё равно обязаны быть: в свойствах таблицы их ровно 38.
	if ($defaultFormsXml) { X $defaultFormsXml.TrimEnd("`r", "`n") }
	else { foreach ($formTag in @("DefaultObjectForm","DefaultRecordForm","DefaultListForm","DefaultChoiceForm")) { X "$i<$formTag/>" } }
	foreach ($presTag in @("ObjectPresentation","ExtendedObjectPresentation","RecordPresentation",
		"ExtendedRecordPresentation","ListPresentation","ExtendedListPresentation","Explanation")) {
		$key = $presTag.Substring(0,1).ToLower() + $presTag.Substring(1)
		Emit-MLText $i $presTag $(if ($t) { $t.$key } else { $null })
	}
	X "$i<IncludeHelpInContents>$(if ($t -and (Get-DslBool $t @('includeHelpInContents') $false)) { 'true' } else { 'false' })</IncludeHelpInContents>"
	X "$i<ReadOnly>$(if ($t -and (Get-DslBool $t @('readOnly') $false)) { 'true' } else { 'false' })</ReadOnly>"
	X "$i<TransactionsIsolationLevel>$(if ($t -and $t.transactionsIsolationLevel) { Normalize-EnumValue "TransactionsIsolationLevel" "$($t.transactionsIsolationLevel)" } else { 'Auto' })</TransactionsIsolationLevel>"
	Emit-EdsFieldRefScalar $i "DataVersionField" $(if ($t) { $t.dataVersionField } else { $null }) $srcName $tableName
	X "$i<EditType>$(if ($x = Get-EnumField $t 'editType' 'EditType') { $x } else { 'InDialog' })</EditType>"
	Emit-MDRefList $i "BasedOn" $(if ($t) { $t.basedOn } else { $null })
	Emit-EdsFieldRefList $i "DataLockFields" $(if ($t) { $t.dataLockFields } else { $null }) $srcName $tableName
	X "$i<DataLockControlMode>$(if ($t -and $t.dataLockControlMode) { "$($t.dataLockControlMode)" } else { 'Automatic' })</DataLockControlMode>"
}

function Build-EdsTableXml {
	# $fieldsXml, $charXml, $defaultFormsXml — уже собранные узлы: их рендерит вызывающий навык
	# своими эмиттерами. Так тело функции не зависит от того, какой это навык.
	param([string]$srcName, [string]$tableName, $entry, [string]$fieldsXml, [string]$charXml, [string]$defaultFormsXml)
	$before = $script:xml.Length

	$tableUuid = New-Guid-String
	X '<?xml version="1.0" encoding="UTF-8"?>'
	X "<MetaDataObject $($script:xmlnsDecl) version=`"$($script:formatVersion)`">"
	X "`t<Table uuid=`"$tableUuid`">"
	# InternalInfo у таблицы эмитится здесь, а не через $script:generatedTypes: имя элемента
	# трёхчастное (Префикс.Источник.Таблица), общая карта такой формы не знает.
	X "`t`t<InternalInfo>"
	foreach ($pair in @(
		@("ExternalDataSourceTableManager",       "Manager"),
		@("ExternalDataSourceTableObject",        "Object"),
		@("ExternalDataSourceTableRef",           "Ref"),
		@("ExternalDataSourceTableList",          "List"),
		@("ExternalDataSourceTableRecord",        "Record"),
		@("ExternalDataSourceTableRecordSet",     "RecordSet"),
		@("ExternalDataSourceTableRecordKey",     "RecordKey"),
		@("ExternalDataSourceTableRecordManager", "RecordManager"))) {
		X "`t`t`t<xr:GeneratedType name=`"$($pair[0]).$srcName.$tableName`" category=`"$($pair[1])`">"
		X "`t`t`t`t<xr:TypeId>$(New-Guid-String)</xr:TypeId>"
		X "`t`t`t`t<xr:ValueId>$(New-Guid-String)</xr:ValueId>"
		X "`t`t`t</xr:GeneratedType>"
	}
	X "`t`t</InternalInfo>"

	X "`t`t<Properties>"
	Emit-EdsTableProperties "`t`t`t" $srcName $tableName $entry.props $charXml $defaultFormsXml
	X "`t`t</Properties>"

	if ($fieldsXml) {
		X "`t`t<ChildObjects>"
		X $fieldsXml.TrimEnd("`r", "`n")
		X "`t`t</ChildObjects>"
	} else {
		X "`t`t<ChildObjects/>"
	}
	X "`t</Table>"
	X "</MetaDataObject>"

	$chunk = $script:xml.ToString($before, $script:xml.Length - $before)
	[void]$script:xml.Remove($before, $script:xml.Length - $before)
	return $chunk
}

# ============================================================
# Section 9: DSL key normalization
# ============================================================

function Resolve-OperationKey([string]$key) {
	$k = $key.ToLower().Trim()
	if ($script:operationSynonyms.ContainsKey($k)) {
		return $script:operationSynonyms[$k]
	}
	return $null
}

function Resolve-ChildTypeKey([string]$key) {
	$k = $key.ToLower().Trim()
	if ($script:childTypeSynonyms.ContainsKey($k)) {
		return $script:childTypeSynonyms[$k]
	}
	return $null
}

# ============================================================
# Section 9.5: Inline mode converter
# ============================================================

function Split-ByCommaOutsideParens([string]$str) {
	$result = @()
	$depth = 0
	$current = ""
	foreach ($ch in $str.ToCharArray()) {
		if ($ch -eq '(') { $depth++ }
		elseif ($ch -eq ')') { $depth-- }
		if ($ch -eq ',' -and $depth -eq 0) {
			$result += $current
			$current = ""
		} else {
			$current += $ch
		}
	}
	if ($current) { $result += $current }
	return ,$result
}

function Convert-InlineToDefinition([string]$operation, [string]$value) {
	# Parse operation: "add-attribute" → ("add", "attribute")
	$opParts = $operation -split '-', 2
	$op = $opParts[0]      # add, remove, modify, set
	$target = $opParts[1]  # attribute, ts, owner, owners, property, etc.

	# Complex property targets
	$complexTargetMap = @{
		"owner" = "Owners"; "owners" = "Owners"
		"registerRecord" = "RegisterRecords"; "registerRecords" = "RegisterRecords"
		"basedOn" = "BasedOn"
		"inputByString" = "InputByString"
		"dataLockField" = "DataLockFields"; "dataLockFields" = "DataLockFields"
		"registeredDocument" = "RegisteredDocuments"; "registeredDocuments" = "RegisteredDocuments"
	}

	if ($complexTargetMap.ContainsKey($target)) {
		$propName = $complexTargetMap[$target]
		$values = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
		# For InputByString, auto-prefix with MetaType.Name.
		if ($propName -eq "InputByString") {
			$prefix = "$($script:objType).$($script:objName)."
			$values = @($values | ForEach-Object {
				if ($_ -notmatch '\.') {
					"$prefix$_"
				} elseif ($_ -notmatch '^(Catalog|Document|InformationRegister|AccumulationRegister|AccountingRegister|CalculationRegister|ChartOfCharacteristicTypes|ChartOfCalculationTypes|ChartOfAccounts|ExchangePlan|BusinessProcess|Task|Enum|Report|DataProcessor)\.') {
					"$prefix$_"
				} else { $_ }
			})
		}
		$def = New-Object PSCustomObject
		$complexAction = if ($op -eq "set") { "set" } else { $op }
		$def | Add-Member -NotePropertyName "_complex" -NotePropertyValue @(
			@{ action = $complexAction; property = $propName; values = $values }
		)
		return $def
	}

	# Предопределённые (Ext/Predefined.xml) — отдельный файл; строим { <op>: { predefined: [...] } }.
	if ($target -eq 'predefined') {
		$items = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
		$inner = New-Object PSCustomObject
		$inner | Add-Member -NotePropertyName 'predefined' -NotePropertyValue $items
		$def = New-Object PSCustomObject
		$def | Add-Member -NotePropertyName $op -NotePropertyValue $inner
		return $def
	}

	# TS attribute operations: dot notation "TSName.AttrDef"
	if ($target -eq "ts-attribute") {
		$items = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
		# Group by TS name
		$tsGroups = [ordered]@{}
		foreach ($item in $items) {
			$dotIdx = $item.IndexOf('.')
			if ($dotIdx -le 0) {
				Die "Invalid ts-attribute format (expected TSName.AttrDef): $item"
			}
			$tsName = $item.Substring(0, $dotIdx).Trim()
			$rest = $item.Substring($dotIdx + 1).Trim()
			if (-not $tsGroups.Contains($tsName)) {
				$tsGroups[$tsName] = @()
			}
			$tsGroups[$tsName] += $rest
		}

		# Build: { modify: { tabularSections: { TSName: { add/remove/modify: ... } } } }
		$tsModObj = New-Object PSCustomObject
		foreach ($tsName in $tsGroups.Keys) {
			$tsChanges = New-Object PSCustomObject
			switch ($op) {
				"add" {
					$tsChanges | Add-Member -NotePropertyName "add" -NotePropertyValue $tsGroups[$tsName]
				}
				"remove" {
					$tsChanges | Add-Member -NotePropertyName "remove" -NotePropertyValue $tsGroups[$tsName]
				}
				"modify" {
					$attrModObj = New-Object PSCustomObject
					foreach ($elemDef in $tsGroups[$tsName]) {
						$colonIdx = $elemDef.IndexOf(':')
						if ($colonIdx -le 0) {
							Die "Invalid modify format (expected Name: key=val): $elemDef"
						}
						$elemName = $elemDef.Substring(0, $colonIdx).Trim()
						$changesPart = $elemDef.Substring($colonIdx + 1).Trim()
						$changesObj = New-Object PSCustomObject
						$changePairs = Split-ByCommaOutsideParens $changesPart
						foreach ($cp in $changePairs) {
							$cp = $cp.Trim()
							$eqIdx = $cp.IndexOf('=')
							if ($eqIdx -gt 0) {
								$ck = $cp.Substring(0, $eqIdx).Trim()
								$cv = $cp.Substring($eqIdx + 1).Trim()
								$changesObj | Add-Member -NotePropertyName $ck -NotePropertyValue $cv
							}
						}
						$attrModObj | Add-Member -NotePropertyName $elemName -NotePropertyValue $changesObj
					}
					$tsChanges | Add-Member -NotePropertyName "modify" -NotePropertyValue $attrModObj
				}
			}
			$tsModObj | Add-Member -NotePropertyName $tsName -NotePropertyValue $tsChanges
		}
		$def = New-Object PSCustomObject
		$modifyObj = New-Object PSCustomObject
		$modifyObj | Add-Member -NotePropertyName "tabularSections" -NotePropertyValue $tsModObj
		$def | Add-Member -NotePropertyName "modify" -NotePropertyValue $modifyObj
		return $def
	}

	# Target → JSON DSL child type
	$targetMap = @{
		"attribute" = "attributes"
		"ts" = "tabularSections"
		"dimension" = "dimensions"
		"resource" = "resources"
		"enumValue" = "enumValues"
		"column" = "columns"
		"form" = "forms"
		"template" = "templates"
		"command" = "commands"
		"property" = "properties"
	}

	$childType = $targetMap[$target]
	if (-not $childType) {
		Write-Error "Unknown inline target: $target"
		exit 1
	}

	$def = New-Object PSCustomObject

	switch ($op) {
		"add" {
			$items = @()
			if ($childType -eq "tabularSections") {
				# TS format: "TSName: attr1_shorthand, attr2_shorthand, ..."
				$tsValues = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
				foreach ($tsVal in $tsValues) {
					$colonIdx = $tsVal.IndexOf(':')
					if ($colonIdx -gt 0) {
						$tsName = $tsVal.Substring(0, $colonIdx).Trim()
						$attrsPart = $tsVal.Substring($colonIdx + 1).Trim()
						# Split attrs by comma (paren-aware), reassemble if part doesn't start with "Name:"
						$rawParts = Split-ByCommaOutsideParens $attrsPart
						$attrStrs = @()
						$current = ""
						foreach ($rp in $rawParts) {
							$rp = $rp.Trim()
							if ($current -and $rp -match '^[А-Яа-яЁёA-Za-z_]\w*\s*:') {
								$attrStrs += $current
								$current = $rp
							} elseif ($current) {
								$current += ", $rp"
							} else {
								$current = $rp
							}
						}
						if ($current) { $attrStrs += $current }
						$items += [PSCustomObject]@{ name = $tsName; attrs = $attrStrs }
					} else {
						# Just a name, no attrs
						$items += $tsVal
					}
				}
			} else {
				# Batch split by ;;
				$items = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
			}
			$addObj = New-Object PSCustomObject
			$addObj | Add-Member -NotePropertyName $childType -NotePropertyValue $items
			$def | Add-Member -NotePropertyName "add" -NotePropertyValue $addObj
		}
		"remove" {
			$items = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
			$removeObj = New-Object PSCustomObject
			$removeObj | Add-Member -NotePropertyName $childType -NotePropertyValue $items
			$def | Add-Member -NotePropertyName "remove" -NotePropertyValue $removeObj
		}
		"modify" {
			if ($childType -eq "properties") {
				# "CodeLength=11 ;; DescriptionLength=150"
				$kvPairs = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
				$propsObj = New-Object PSCustomObject
				foreach ($kv in $kvPairs) {
					$eqIdx = $kv.IndexOf('=')
					if ($eqIdx -gt 0) {
						$k = $kv.Substring(0, $eqIdx).Trim()
						$v = $kv.Substring($eqIdx + 1).Trim()
						$propsObj | Add-Member -NotePropertyName $k -NotePropertyValue $v
					} else {
						Die "Invalid property format (expected Key=Value): $kv"
					}
				}
				$modifyObj = New-Object PSCustomObject
				$modifyObj | Add-Member -NotePropertyName "properties" -NotePropertyValue $propsObj
				$def | Add-Member -NotePropertyName "modify" -NotePropertyValue $modifyObj
			} else {
				# "ElementName: key=val, key=val ;; Element2: key=val"
				$elemDefs = @($value -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
				$childModObj = New-Object PSCustomObject
				foreach ($elemDef in $elemDefs) {
					$colonIdx = $elemDef.IndexOf(':')
					if ($colonIdx -le 0) {
						Die "Invalid modify format (expected Name: key=val): $elemDef"
					}
					$elemName = $elemDef.Substring(0, $colonIdx).Trim()
					$changesPart = $elemDef.Substring($colonIdx + 1).Trim()
					$changesObj = New-Object PSCustomObject
					$changePairs = Split-ByCommaOutsideParens $changesPart
					foreach ($cp in $changePairs) {
						$cp = $cp.Trim()
						$eqIdx = $cp.IndexOf('=')
						if ($eqIdx -gt 0) {
							$ck = $cp.Substring(0, $eqIdx).Trim()
							$cv = $cp.Substring($eqIdx + 1).Trim()
							$changesObj | Add-Member -NotePropertyName $ck -NotePropertyValue $cv
						}
					}
					$childModObj | Add-Member -NotePropertyName $elemName -NotePropertyValue $changesObj
				}
				$modifyObj = New-Object PSCustomObject
				$modifyObj | Add-Member -NotePropertyName $childType -NotePropertyValue $childModObj
				$def | Add-Member -NotePropertyName "modify" -NotePropertyValue $modifyObj
			}
		}
	}

	return $def
}

# ============================================================
# Section 10: ADD operations
# ============================================================

function Find-InsertionPoint {
	param([string]$xmlTag, $parsed, [string]$kind = "")
	# Returns $refNode for Insert-BeforeElement (null = append)
	# $kind — вид владельца контейнера для канона (по умолчанию вид объекта; для ТЧ — TabularSection)

	if (-not $script:childObjectsEl) { return $null }

	# Positional: after/before
	if ($parsed.after) {
		$afterEl = Find-ElementByName $script:childObjectsEl $xmlTag $parsed.after
		if ($afterEl) {
			# Insert after = insert before the next element sibling, какого бы вида он ни был:
			# за последним элементом группы идёт уже следующая группа, а не конец ChildObjects
			$next = $afterEl.NextSibling
			while ($next -and $next.NodeType -ne 'Element') { $next = $next.NextSibling }
			return $next
		} else {
			Warn "after='$($parsed.after)': element '$($parsed.after)' not found in $xmlTag, using default position"
		}
	}
	if ($parsed.before) {
		$beforeEl = Find-ElementByName $script:childObjectsEl $xmlTag $parsed.before
		if ($beforeEl) { return $beforeEl }
		Warn "before='$($parsed.before)': element '$($parsed.before)' not found in $xmlTag, using default position"
	}

	# Default: after last element of this type, or in canonical position of the owner kind
	if (-not $kind) { $kind = $script:objType }
	return Find-ChildAnchor $script:childObjectsEl $xmlTag $kind
}

function Process-Add($addDef) {
	$addDef.PSObject.Properties | ForEach-Object {
		$rawKey = $_.Name
		$items = $_.Value
		if ($rawKey -in @('predefined','предопределенные','предопределённые')) {
			Add-PredefinedItems $items
			return
		}
		$childType = Resolve-ChildTypeKey $rawKey

		if (-not $childType) {
			Die "Unknown add child type: $rawKey"
		}

		# Validate allowed. Проверяем НАЛИЧИЕ ключа, а не истинность списка: пустой список
		# ($script:objType без допустимых детей) трактовался как «ограничений нет», и чужой
		# ребёнок молча записывался в объект.
		if ($script:validChildTypes.ContainsKey($script:objType)) {
			$allowed = $script:validChildTypes[$script:objType]
			if ($childType -notin $allowed) {
				Die "$childType not allowed for $($script:objType)"
			}
		}

		$xmlTag = $script:childTypeToXmlTag[$childType]
		if (-not $xmlTag) {
			Die "No XML tag mapping for $childType"
		}

		Ensure-ChildObjectsOpen
		$indent = Get-ChildIndent $script:childObjectsEl
		$existingNames = Get-AllChildNames

		switch ($childType) {
			"attributes" {
				foreach ($item in $items) {
					$parsed = Parse-AttributeShorthand $item
					if ($existingNames.ContainsKey($parsed.name)) {
						Warn "Attribute '$($parsed.name)' already exists, skipping"
						continue
					}
					$context = Get-AttributeContext
					$fragmentXml = Build-AttributeFragment $parsed $context $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Attribute" $parsed
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added attribute: $($parsed.name)"
					$script:addCount++
					$existingNames[$parsed.name] = "Attribute"
				}
			}
			"tables" {
				# Таблица внешнего источника — ОТДЕЛЬНЫЙ файл рядом с файлом источника плюс имя
				# в его ChildObjects. Единственная операция навыка, создающая файл: без неё
				# добавить таблицу в существующий источник было нечем (пересборка источника
				# целиком меняет его uuid и оставляет файлы выброшенных таблиц сиротами).
				$srcDir = Join-Path (Split-Path -Parent $resolvedPath) $script:objName
				$tablesDir = Join-Path $srcDir "Tables"
				foreach ($entry in (Get-EdsTables $items).GetEnumerator()) {
					$tblName = $entry.Key
					# Характеристики и слоты форм точечным добавлением не задаются: первые требуют
					# эмиттера характеристик (живёт в meta-compile), вторые назначает form-add при
					# добавлении формы. Молча проглотить ключ нельзя — модель решит, что он сработал.
					$tv = $entry.Value.props
					if ($tv) {
						foreach ($k in @("characteristics","defaultObjectForm","defaultRecordForm","defaultListForm","defaultChoiceForm")) {
							if ($tv.$k) {
								Die "Ключ '$k' не поддержан при добавлении таблицы: форму назначает навык form-add, характеристики — навык meta-compile."
							}
						}
					}
					if (-not $tblName) { continue }
					if ($existingNames.ContainsKey($tblName)) {
						Warn "Table '$tblName' already exists, skipping"
						continue
					}
					$tablePath = Join-Path $tablesDir "$tblName.xml"
					if (Test-PendingOrFile $tablePath) {
						Warn "Файл таблицы уже существует: $tablePath — пропускаю"
						continue
					}
					$fieldParts = @()
					foreach ($f in @($entry.Value.fields)) {
						$fieldParts += Build-AttributeFragment (Parse-AttributeShorthand $f) "eds-field" "`t`t`t" "Field"
					}
					$fieldsXml = $fieldParts -join "`r`n"
					$tableXml = Build-EdsTableXml $script:objName $tblName $entry.Value $fieldsXml "" ""
					$script:pendingWrites[$tablePath] = $tableXml.TrimEnd("`r", "`n")
					$fragmentXml = "$indent<Table>$(Esc-XmlText $tblName)</Table>"
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Table" @{ name = $tblName }
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added table: $tblName ($tablePath)"
					$script:addCount++
					$existingNames[$tblName] = "Table"
				}
			}
			"functions" {
				# Функция живёт узлом внутри файла источника — отдельного файла у неё нет.
				foreach ($prop in $items.PSObject.Properties) {
					$fnName = $prop.Name
					if ($existingNames.ContainsKey($fnName)) {
						Warn "Function '$fnName' already exists, skipping"
						continue
					}
					$before = $script:xml.Length
					$fnVal = $prop.Value
					$fnReturns = if ($fnVal -is [string]) { "String" }
					             elseif ($fnVal.returns) { "$($fnVal.returns)" }
					             elseif ($fnVal.returnType) { "$($fnVal.returnType)" } else { "String" }
					$fnNoValue = (-not ($fnVal -is [string])) -and ($null -ne $fnVal.returnValue) -and ($fnVal.returnValue -ne $true)
					$fnTypeXml = if ($fnNoValue) { "" } else { Build-ValueTypeXml "$indent`t`t" $fnReturns }
					Emit-EdsFunction $indent $fnName $fnVal $fnTypeXml
					$fragmentXml = $script:xml.ToString($before, $script:xml.Length - $before)
					[void]$script:xml.Remove($before, $script:xml.Length - $before)
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Function" @{ name = $fnName }
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added function: $fnName"
					$script:addCount++
					$existingNames[$fnName] = "Function"
				}
			}
			"fields" {
				# Поле таблицы внешнего источника: тот же парсер реквизита, свой тег и контекст.
				foreach ($item in $items) {
					$parsed = Parse-AttributeShorthand $item
					if ($existingNames.ContainsKey($parsed.name)) {
						Warn "Field '$($parsed.name)' already exists, skipping"
						continue
					}
					$fragmentXml = Build-AttributeFragment $parsed "eds-field" $indent "Field"
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Field" $parsed
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added field: $($parsed.name)"
					$script:addCount++
					$existingNames[$parsed.name] = "Field"
				}
			}
			"tabularSections" {
				foreach ($item in $items) {
					$tsName = if ($item -is [string]) { "$item" } else { "$($item.name)" }
					if ($existingNames.ContainsKey($tsName)) {
						Warn "TabularSection '$tsName' already exists, skipping"
						continue
					}
					$tsDef = if ($item -is [string]) { @{ name = $item } } else { $item }
					$fragmentXml = Build-TabularSectionFragment $tsDef $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "TabularSection" @{ after = ""; before = "" }
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added tabular section: $tsName"
					$script:addCount++
					$existingNames[$tsName] = "TabularSection"
				}
			}
			"dimensions" {
				foreach ($item in $items) {
					$parsed = Parse-AttributeShorthand $item
					if ($existingNames.ContainsKey($parsed.name)) {
						Warn "Dimension '$($parsed.name)' already exists, skipping"
						continue
					}
					$fragmentXml = Build-DimensionFragment $parsed $script:objType $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Dimension" $parsed
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added dimension: $($parsed.name)"
					$script:addCount++
					$existingNames[$parsed.name] = "Dimension"
				}
			}
			"resources" {
				foreach ($item in $items) {
					$parsed = Parse-AttributeShorthand $item
					if ($existingNames.ContainsKey($parsed.name)) {
						Warn "Resource '$($parsed.name)' already exists, skipping"
						continue
					}
					$fragmentXml = Build-ResourceFragment $parsed $script:objType $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Resource" $parsed
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added resource: $($parsed.name)"
					$script:addCount++
					$existingNames[$parsed.name] = "Resource"
				}
			}
			"enumValues" {
				foreach ($item in $items) {
					$parsed = Parse-EnumValueShorthand $item
					if ($existingNames.ContainsKey($parsed.name)) {
						Warn "EnumValue '$($parsed.name)' already exists, skipping"
						continue
					}
					$fragmentXml = Build-EnumValueFragment $parsed $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "EnumValue" $parsed
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added enum value: $($parsed.name)"
					$script:addCount++
					$existingNames[$parsed.name] = "EnumValue"
				}
			}
			"columns" {
				foreach ($item in $items) {
					$colName = if ($item -is [string]) { "$item" } else { "$($item.name)" }
					if ($existingNames.ContainsKey($colName)) {
						Warn "Column '$colName' already exists, skipping"
						continue
					}
					$fragmentXml = Build-ColumnFragment $item $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Column" @{ after = ""; before = "" }
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added column: $colName"
					$script:addCount++
					$existingNames[$colName] = "Column"
				}
			}
			{ $_ -in @("forms","templates") } {
				# Форма и макет регистрируются голым текстом (<Form>Имя</Form>) и требуют ещё и
				# собственных файлов. И то и другое делают form-add / template-add — дублировать
				# эту ответственность здесь нельзя: получится висячая регистрация без файла.
				$skillName = if ($childType -eq "forms") { "form-add" } else { "template-add" }
				$whatName  = if ($childType -eq "forms") { "Форму" } else { "Макет" }
				Die "$whatName добавляет навык $skillName (он создаёт и файл, и запись в ChildObjects). meta-edit этого не делает."
			}
			"commands" {
				foreach ($item in $items) {
					$itemName = if ($item -is [string]) { "$item" } else { "$($item.name)" }
					if ($existingNames.ContainsKey($itemName)) {
						Warn "Command '$itemName' already exists, skipping"
						continue
					}
					$reservedCmd = (Get-ReservedCommandNames)[$script:objType]
					if ($reservedCmd -and ($reservedCmd -contains $itemName)) {
						Die "meta-edit: имя команды '$itemName' совпадает со стандартной командой объекта '$($script:objType)'. Выберите другое имя."
					}
					# У команды есть модуль обработчика (Commands/<Имя>/Ext/CommandModule.bsl) — в корпусе
					# он есть у всех команд без исключения. Пишем ту же заготовку, что и meta-compile.
					$cmdExtDir = Join-Path (Join-Path (Join-Path (Join-Path (Split-Path -Parent $resolvedPath) $script:objName) "Commands") $itemName) "Ext"
					$cmdModPath = Join-Path $cmdExtDir "CommandModule.bsl"
					$script:pendingWrites[$cmdModPath] = "&НаКлиенте`r`nПроцедура ОбработкаКоманды(ПараметрКоманды, ПараметрыВыполненияКоманды)`r`n`r`n`t// Вставьте обработчик команды.`r`n`r`nКонецПроцедуры`r`n"
					$fragmentXml = Build-CommandFragment $itemName $indent
					$nodes = Import-Fragment $fragmentXml
					$refNode = Find-InsertionPoint "Command" @{ after = ""; before = "" }
					foreach ($node in $nodes) {
						Insert-BeforeElement $script:childObjectsEl $node $refNode $indent
					}
					Info "Added command: $itemName ($cmdModPath)"
					$script:addCount++
					$existingNames[$itemName] = "Command"
				}
			}
		}
	}
}

# ============================================================
# Section 11: REMOVE operations
# ============================================================

function Process-Remove($removeDef) {
	$removeDef.PSObject.Properties | ForEach-Object {
		$rawKey = $_.Name
		$names = $_.Value
		$childType = Resolve-ChildTypeKey $rawKey

		if (-not $childType) {
			Die "Unknown remove child type: $rawKey"
		}
		if ($childType -eq "properties") {
			Die "Cannot remove properties — use modify instead"
		}
		if ($childType -in @("forms","templates")) {
			# Снять регистрацию мало — надо удалить и файлы; это делают form-remove / template-remove.
			$skillName = if ($childType -eq "forms") { "form-remove" } else { "template-remove" }
			$whatName  = if ($childType -eq "forms") { "Форму" } else { "Макет" }
			Die "$whatName удаляет навык $skillName (он убирает и файлы, и запись в ChildObjects). meta-edit этого не делает."
		}

		$xmlTag = $script:childTypeToXmlTag[$childType]
		if (-not $xmlTag -or -not $script:childObjectsEl) {
			Warn "No ChildObjects or unknown tag for $childType"
			return
		}

		foreach ($name in $names) {
			$nameStr = "$name"
			$el = Find-ElementByName $script:childObjectsEl $xmlTag $nameStr
			if (-not $el) {
				Warn "$xmlTag '$nameStr' not found, skipping remove"
				continue
			}
			Remove-NodeWithWhitespace $el
			Info "Removed $($xmlTag.ToLower()): $nameStr"
			$script:removeCount++
		}
	}

	# Collapse if empty
	Collapse-ChildObjectsIfEmpty
}

# ============================================================
# Section 12: MODIFY operations
# ============================================================

function Modify-Properties($propsDef) {
	$propsDef.PSObject.Properties | ForEach-Object {
		$rawPropName = $_.Name
		$isTypeAdd = ("$rawPropName" -match '^type\s*\+$')
		$propName = if ($isTypeAdd) { 'Type' } else { Get-CanonicalName $rawPropName ($script:knownObjectProps + @($script:complexPropertyMap.Keys)) }
		$propValue = $_.Value

		# Свойство-список: наличие элемента решает Get-ListPropertyElement (тип объекта, заимствование)
		if ($script:complexPropertyMap.ContainsKey($propName)) {
			$valuesList = @()
			if ($propValue -is [array]) {
				$valuesList = @($propValue | ForEach-Object { "$_" })
			} else {
				$valuesList = @("$propValue" -split ';;' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
			}
			Set-ComplexProperty $propName $valuesList
			return
		}

		# Find the property element in Properties
		$propEl = $null
		foreach ($child in $script:propertiesEl.ChildNodes) {
			if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $propName) {
				$propEl = $child
				break
			}
		}

		if (-not $propEl) {
			# create-if-missing: известное свойство создаём (порядок 1С терпит — append); неизвестное → ошибка (опечатка)
			if ($script:knownObjectProps -notcontains $propName) {
				Write-Error "modify-property: неизвестное свойство '$propName' — нет такого свойства объекта (опечатка?)"
				exit 1
			}
			$newNodes = Import-Fragment "<$propName/>"
			if ($newNodes.Count -gt 0) {
				Insert-PropertyInOrder $script:propertiesEl $newNodes[0] $null $propName
				$propEl = $newNodes[0]
			} else {
				Die "Property '$propName': could not create element"
			}
		}

		# Многоязычная строка (синоним, представления, пояснение…): простой текст в таком теге платформа
		# не загружает. Узел заменяется целиком — и пустой, и уже заполненный.
		if ($script:localStringObjectProps -ccontains $propName) {
			$mlNodes = Import-Fragment (Build-MLTextXml (Get-ChildIndent $script:propertiesEl) $propName $propValue)
			if ($mlNodes.Count -gt 0) {
				# InsertBefore+RemoveChild сохраняет whitespace позиции (как Set-AttrPropertyElement)
				$script:propertiesEl.InsertBefore($mlNodes[0], $propEl) | Out-Null
				$script:propertiesEl.RemoveChild($propEl) | Out-Null
				$shown = if ($propValue -is [System.Management.Automation.PSCustomObject]) { ($propValue.PSObject.Properties | ForEach-Object { "$($_.Name): $($_.Value)" }) -join '; ' }
					elseif ($propValue -is [System.Collections.IDictionary]) { ($propValue.Keys | ForEach-Object { "${_}: $($propValue[$_])" }) -join '; ' }
					else { "$propValue" }
				Info "Modified property: $propName = $shown"
				$script:modifyCount++
			}
			return
		}

		# Handle boolean values
		$valueStr = "$propValue"
		if ($propValue -is [bool]) {
			$valueStr = if ($propValue) { "true" } else { "false" }
		}

		# Structural value-type property (корневой <Type> у Константы, ПВХ) —
		# перестроить дескриптор типа через Build-ValueTypeXml (не расплющивать в скаляр)
		if ($propName -ceq "Type") {
			if ($isTypeAdd) {
				$isAdopted = Test-ObjectAdopted
				if (Add-TypeToTarget $script:objElement $script:propertiesEl $propValue $isAdopted "Type of $($script:objType).$($script:objName)") {
					$script:modifyCount++
				}
				return
			}
			if (Test-ObjectAdopted) {
				Die "type= replaces the type of an own property only; the type of borrowed $($script:objType).$($script:objName) is inherited from the main configuration — use type+= to add types"
			}
			$typeIndent = Get-ChildIndent $script:propertiesEl
			$newTypeXml = Build-ValueTypeXml $typeIndent $valueStr
			$newTypeNodes = Import-Fragment $newTypeXml
			if ($newTypeNodes.Count -gt 0) {
				# ReplaceChild сохраняет whitespace до/после узла на месте (без склейки отступов)
				$script:propertiesEl.ReplaceChild($newTypeNodes[0], $propEl) | Out-Null
				Info "Modified property: Type = $valueStr"
				$script:modifyCount++
			}
			return
		}

		# Guard: не расплющивать структурное свойство (с дочерними узлами) в скалярный текст —
		# это молча повредит XML. Завершаем ошибкой ДО записи файла.
		$hasChildElements = $false
		foreach ($ch in $propEl.ChildNodes) {
			if ($ch.NodeType -eq 'Element') { $hasChildElements = $true; break }
		}
		if ($hasChildElements) {
			Write-Error "modify-property: свойство '$propName' структурное (содержит дочерние узлы) — установка скалярного текста повредит XML; не поддерживается"
			exit 1
		}

		# Значение свойства-перечисления приводим к канону (как это делает meta-compile): иначе
		# в XML уезжает то, что дала модель, и платформа отвергает выгрузку уже при загрузке.
		# Неизвестное свойство функция пропускает как есть, неизвестное значение — отвергает.
		# QuickChoice константы и общего реквизита — перечисление: булево → Use/DontUse, как в meta-compile.
		$qcb = if ($propName -ceq 'QuickChoice' -and $script:validEnumValues.ContainsKey("$script:objType.QuickChoice")) { ConvertFrom-QuickChoiceBool $propValue } else { $null }
		$valueStr = if ($qcb) { $qcb } else { Normalize-EnumValue $propName $valueStr }

		$propEl.InnerText = $valueStr
		Info "Modified property: $propName = $valueStr"
		$script:modifyCount++

		# Код/номер нулевой длины не может стоять во вводе по строке: платформа отвергает загрузку —
		# «Указано неверное поле для ввода по строке: Код/Номер». Убираем поле вслед за длиной.
		if (($propName -ceq 'CodeLength' -or $propName -ceq 'NumberLength') -and $valueStr.Trim() -eq '0') {
			$stdAttr = if ($propName -ceq 'CodeLength') { 'Code' } else { 'Number' }
			$ibEl = $null
			foreach ($child in $script:propertiesEl.ChildNodes) {
				if ($child.NodeType -eq 'Element' -and $child.LocalName -eq 'InputByString') { $ibEl = $child; break }
			}
			if ($ibEl) {
				$cur = @($ibEl.ChildNodes | Where-Object { $_.NodeType -eq 'Element' } | ForEach-Object { $_.InnerText.Trim() })
				$keep = @($cur | Where-Object { $_ -cnotmatch "\.StandardAttribute\.$stdAttr$" })
				if ($keep.Count -lt $cur.Count) {
					Set-ComplexProperty "InputByString" $keep
					Info "InputByString: removed StandardAttribute.$stdAttr ($propName=0 — a zero-length field cannot be an input-by-string field)"
				}
			}
		}
	}
}

# Значение перечисления из поля объекта DSL (реквизит, таблица внешнего источника…). Не задано —
# только null или пустая строка: false — значение, его проверит список, а не молча заменит умолчание.
function Get-EnumField($obj, [string]$field, [string]$propName) {
	if ($null -eq $obj) { return "" }
	$v = $obj.$field
	if ($null -eq $v -or "$v" -eq '') { return "" }
	return (Normalize-EnumValue $propName "$v")
}

# QuickChoice-перечисление (реквизит, константа, общий реквизит) из булева: true → Use, false → DontUse;
# строки "true"/"false" — так же (строчная форма). Иначе $null — значение идёт обычной нормализацией.
function ConvertFrom-QuickChoiceBool($v) {
	if ($v -is [bool]) { return $(if ($v) { 'Use' } else { 'DontUse' }) }
	if ("$v" -eq 'true') { return 'Use' }
	if ("$v" -eq 'false') { return 'DontUse' }
	return $null
}

# Значение свойства реквизита/измерения/ресурса/ТЧ. QuickChoice здесь — перечисление (Auto/Use/
# DontUse): булево — Use/DontUse, как в meta-compile (литерал true/false платформа не примет). Список —
# контекстный («Attribute.QuickChoice», «TabularSection.Use»), если он есть, иначе общий по свойству.
function Get-ChildPropValue([string]$xmlTag, [string]$changeProp, $changeValue) {
	if ($changeProp -ceq 'QuickChoice') {
		$qcb = ConvertFrom-QuickChoiceBool $changeValue
		if ($qcb) { return $qcb }
	}
	if ($changeValue -is [bool]) { return $(if ($changeValue) { "true" } else { "false" }) }
	$ctx = if ($xmlTag -ceq 'TabularSection') { 'TabularSection' } else { 'Attribute' }
	$enumKey = if ($script:validEnumValues.ContainsKey("$ctx.$changeProp")) { "$ctx.$changeProp" } else { $changeProp }
	return (Normalize-EnumValue $enumKey "$changeValue")
}

function Modify-ChildElements($modifyDef, [string]$childType) {
	$xmlTag = $script:childTypeToXmlTag[$childType]
	if (-not $xmlTag -or -not $script:childObjectsEl) {
		Die "No ChildObjects or unknown tag for $childType"
	}

	$modifyDef.PSObject.Properties | ForEach-Object {
		$elemName = $_.Name
		$changes = $_.Value

		$el = Find-ElementByName $script:childObjectsEl $xmlTag $elemName
		if (-not $el) {
			# ТЧ заимствованного объекта появляется в расширении только заимствованием — подсказать как
			$hint = ""
			$belonging = Find-PropertyElement 'ObjectBelonging'
			if ($xmlTag -ceq 'TabularSection' -and $belonging -and $belonging.InnerText -ceq 'Adopted') {
				$hint = " — in an extension, borrow it first: cfe-borrow -Object $($script:objType).$($script:objName).TabularSection.$elemName"
			}
			Die "$xmlTag '$elemName' not found for modify$hint"
		}

		# Find Properties inside the element
		$propsEl = $null
		foreach ($gc in $el.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Properties") {
				$propsEl = $gc; break
			}
		}
		if (-not $propsEl) {
			Die "$xmlTag '$elemName': no Properties element found"
		}

		$changes.PSObject.Properties | ForEach-Object {
			$changeProp = Get-CanonicalName $_.Name ($script:childModifyKeys + $script:knownChildProps)
			$changeValue = $_.Value

			# TS child attribute operations (add/remove/modify attrs inside a TabularSection)
			if ($xmlTag -eq "TabularSection" -and $changeProp -in @("add","remove","modify")) {
				# Find ChildObjects inside this TS element
				$tsChildObjEl = $null
				foreach ($gc in $el.ChildNodes) {
					if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "ChildObjects") {
						$tsChildObjEl = $gc; break
					}
				}

				switch ($changeProp) {
					"add" {
						if (-not $tsChildObjEl) {
							Die "TS '$elemName' has no ChildObjects element, cannot add attributes"
						}
						# Ensure ChildObjects is open (not self-closing empty)
						$hasTsChildElements = $false
						foreach ($ch in $tsChildObjEl.ChildNodes) {
							if ($ch.NodeType -eq 'Element') { $hasTsChildElements = $true; break }
						}
						if (-not $hasTsChildElements) {
							$tsCoIndent = Get-ChildIndent $el
							$tsCloseWs = $script:xmlDoc.CreateWhitespace("`r`n$tsCoIndent")
							$tsChildObjEl.AppendChild($tsCloseWs) | Out-Null
						}
						foreach ($attrDef in @($changeValue)) {
							$parsed = Parse-AttributeShorthand $attrDef
							$existing = Find-ElementByName $tsChildObjEl "Attribute" $parsed.name
							if ($existing) {
								Warn "Attribute '$($parsed.name)' already exists in TS '$elemName', skipping"
								continue
							}
							$tsAttrIndent = Get-ChildIndent $tsChildObjEl
							$tsAttrContext = if ($script:objType -in @("DataProcessor","Report","ExternalDataProcessor","ExternalReport")) { "processor-tabular" } else { "tabular" }
							$fragmentXml = Build-AttributeFragment $parsed $tsAttrContext $tsAttrIndent
							$nodes = Import-Fragment $fragmentXml
							$savedCO = $script:childObjectsEl
							$script:childObjectsEl = $tsChildObjEl
							$refNode = Find-InsertionPoint "Attribute" $parsed "TabularSection"
							$script:childObjectsEl = $savedCO
							foreach ($node in $nodes) {
								Insert-BeforeElement $tsChildObjEl $node $refNode $tsAttrIndent
							}
							Info "Added attribute to TS '$elemName': $($parsed.name)"
							$script:addCount++
						}
					}
					"remove" {
						if (-not $tsChildObjEl) {
							Warn "TS '$elemName' has no ChildObjects, cannot remove attributes"
							return
						}
						foreach ($attrName in @($changeValue)) {
							$attrEl = Find-ElementByName $tsChildObjEl "Attribute" "$attrName"
							if (-not $attrEl) {
								Warn "Attribute '$attrName' not found in TS '$elemName', skipping"
								continue
							}
							Remove-NodeWithWhitespace $attrEl
							Info "Removed attribute from TS '$elemName': $attrName"
							$script:removeCount++
						}
					}
					"modify" {
						if (-not $tsChildObjEl) {
							Die "TS '$elemName' has no ChildObjects, cannot modify attributes"
						}
						# Temporarily swap childObjectsEl and recurse
						$savedChildObjEl = $script:childObjectsEl
						$script:childObjectsEl = $tsChildObjEl
						Modify-ChildElements $changeValue "attributes"
						$script:childObjectsEl = $savedChildObjEl
					}
				}
				return  # Skip normal property modification
			}

			switch ($changeProp) {
				"name" {
					# Rename
					$nameEl = $null
					foreach ($gc in $propsEl.ChildNodes) {
						if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Name") {
							$nameEl = $gc; break
						}
					}
					if ($nameEl) {
						$oldName = $nameEl.InnerText.Trim()
						$newName = "$changeValue"
						if ($xmlTag -eq "Command") {
							$reservedCmd = (Get-ReservedCommandNames)[$script:objType]
							if ($reservedCmd -and ($reservedCmd -contains $newName)) {
								Die "meta-edit: имя команды '$newName' совпадает со стандартной командой объекта '$($script:objType)'. Выберите другое имя."
							}
						}
						$nameEl.InnerText = $newName

						# Update Synonym if it was auto-generated (matches old CamelCase split)
						$oldSynonym = Split-CamelCase $oldName
						$synEl = $null
						foreach ($gc in $propsEl.ChildNodes) {
							if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Synonym") {
								$synEl = $gc; break
							}
						}
						if ($synEl) {
							# Check if current synonym matches auto-generated from old name
							$currentSyn = ""
							foreach ($item in $synEl.ChildNodes) {
								if ($item.NodeType -eq 'Element' -and $item.LocalName -eq "item") {
									foreach ($gc in $item.ChildNodes) {
										if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "content") {
											$currentSyn = $gc.InnerText.Trim()
										}
									}
								}
							}
							# Без учёта регистра: авто-синоним «ИНН» против разбивки «Инн»
							if ($currentSyn -ieq $oldSynonym -or -not $currentSyn) {
								$newSynonym = Split-CamelCase $newName
								$synXml = Build-MLTextXml (Get-ChildIndent $propsEl) "Synonym" $newSynonym
								$newSynNodes = Import-Fragment $synXml
								if ($newSynNodes.Count -gt 0) {
									$propsEl.InsertBefore($newSynNodes[0], $synEl) | Out-Null
									$propsEl.RemoveChild($synEl) | Out-Null
								}
							}
						}

						Info "Renamed ${xmlTag}: $oldName -> $newName"
						$script:modifyCount++
					}
				}
				"type+" {
					$isAdopted = Test-PropsAdopted $propsEl
					if (Add-TypeToTarget $el $propsEl $changeValue $isAdopted "$xmlTag '$elemName'") {
						$script:modifyCount++
					}
				}
				"type" {
					if (Test-PropsAdopted $propsEl) {
						Die "type= replaces the type of an own property only; the type of borrowed $xmlTag '$elemName' is inherited from the main configuration — use type+= to add types"
					}
					# Change type
					$typeEl = $null
					foreach ($gc in $propsEl.ChildNodes) {
						if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Type") {
							$typeEl = $gc; break
						}
					}
					$newTypeStr = "$changeValue"
					$typeIndent = Get-ChildIndent $propsEl
					$newTypeXml = Build-ValueTypeXml $typeIndent $newTypeStr

					$newTypeNodes = Import-Fragment $newTypeXml
					if ($typeEl -and $newTypeNodes.Count -gt 0) {
						$propsEl.InsertBefore($newTypeNodes[0], $typeEl) | Out-Null
						$propsEl.RemoveChild($typeEl) | Out-Null
					} elseif ($newTypeNodes.Count -gt 0) {
						# No existing Type — insert after Comment
						$commentEl = $null
						foreach ($gc in $propsEl.ChildNodes) {
							if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Comment") {
								$commentEl = $gc; break
							}
						}
						if ($commentEl) {
							Insert-BeforeElement $propsEl $newTypeNodes[0] $commentEl.NextSibling $typeIndent
						}
					}

					# Also update FillValue if present
					$fillValEl = $null
					foreach ($gc in $propsEl.ChildNodes) {
						if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "FillValue") {
							$fillValEl = $gc; break
						}
					}
					if ($fillValEl) {
						$fillIndent = Get-ChildIndent $propsEl
						$newFillXml = Build-FillValueXml $fillIndent $newTypeStr
						$newFillNodes = Import-Fragment $newFillXml
						if ($newFillNodes.Count -gt 0) {
							$propsEl.InsertBefore($newFillNodes[0], $fillValEl) | Out-Null
							$propsEl.RemoveChild($fillValEl) | Out-Null
						}
					}

					Info "Changed type of $xmlTag '$elemName': $newTypeStr"
					$script:modifyCount++
				}
				"synonym" {
					$synEl = $null
					foreach ($gc in $propsEl.ChildNodes) {
						if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq "Synonym") {
							$synEl = $gc; break
						}
					}
					$synIndent = Get-ChildIndent $propsEl
					$newSynXml = Build-MLTextXml $synIndent "Synonym" "$changeValue"
					$newSynNodes = Import-Fragment $newSynXml
					if ($synEl -and $newSynNodes.Count -gt 0) {
						# InsertBefore+RemoveChild сохраняет whitespace позиции (InsertAfter+Remove-NodeWithWhitespace
						# склеивал узел с предыдущим: </Name><Synonym>)
						$propsEl.InsertBefore($newSynNodes[0], $synEl) | Out-Null
						$propsEl.RemoveChild($synEl) | Out-Null
					}
					Info "Changed synonym of $xmlTag '$elemName': $changeValue"
					$script:modifyCount++
				}
				"Format" {
					if (Set-AttrPropertyElement $propsEl "Format" (Build-MLTextXml (Get-ChildIndent $propsEl) "Format" "$changeValue")) {
						Info "Set $xmlTag '$elemName'.Format"; $script:modifyCount++
					}
				}
				"EditFormat" {
					if (Set-AttrPropertyElement $propsEl "EditFormat" (Build-MLTextXml (Get-ChildIndent $propsEl) "EditFormat" "$changeValue")) {
						Info "Set $xmlTag '$elemName'.EditFormat"; $script:modifyCount++
					}
				}
				"ToolTip" {
					if (Set-AttrPropertyElement $propsEl "ToolTip" (Build-MLTextXml (Get-ChildIndent $propsEl) "ToolTip" "$changeValue")) {
						Info "Set $xmlTag '$elemName'.ToolTip"; $script:modifyCount++
					}
				}
				"ChoiceForm" {
					if (Set-AttrPropertyElement $propsEl "ChoiceForm" "<ChoiceForm>$(Esc-XmlText "$changeValue")</ChoiceForm>") {
						Info "Set $xmlTag '$elemName'.ChoiceForm"; $script:modifyCount++
					}
				}
				"MinValue" {
					if (Set-AttrPropertyElement $propsEl "MinValue" (Build-MinMaxValueXml "MinValue" $changeValue)) {
						Info "Set $xmlTag '$elemName'.MinValue"; $script:modifyCount++
					}
				}
				"MaxValue" {
					if (Set-AttrPropertyElement $propsEl "MaxValue" (Build-MinMaxValueXml "MaxValue" $changeValue)) {
						Info "Set $xmlTag '$elemName'.MaxValue"; $script:modifyCount++
					}
				}
				"LinkByType" {
					if (Set-AttrPropertyElement $propsEl "LinkByType" (Build-LinkByTypeXml (Get-ChildIndent $propsEl) $changeValue)) {
						Info "Set $xmlTag '$elemName'.LinkByType"; $script:modifyCount++
					}
				}
				"ChoiceParameterLinks" {
					if (Set-AttrPropertyElement $propsEl "ChoiceParameterLinks" (Build-ChoiceParameterLinksXml (Get-ChildIndent $propsEl) $changeValue)) {
						Info "Set $xmlTag '$elemName'.ChoiceParameterLinks"; $script:modifyCount++
					}
				}
				"ChoiceParameters" {
					if (Set-AttrPropertyElement $propsEl "ChoiceParameters" (Build-ChoiceParametersXml (Get-ChildIndent $propsEl) $changeValue)) {
						Info "Set $xmlTag '$elemName'.ChoiceParameters"; $script:modifyCount++
					}
				}
				"FillValue" {
					if (Set-AttrPropertyElement $propsEl "FillValue" (Build-FillValueExplicitXml (Get-AttrTypeStrFromXml $propsEl) $changeValue)) {
						Info "Set $xmlTag '$elemName'.FillValue"; $script:modifyCount++
					}
				}
				default {
					# Scalar property change (Indexing, FillChecking, Use, etc.)
					$scalarEl = $null
					foreach ($gc in $propsEl.ChildNodes) {
						if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq $changeProp) {
							$scalarEl = $gc; break
						}
					}
					if ($scalarEl) {
						$valueStr = Get-ChildPropValue $xmlTag $changeProp $changeValue
						$scalarEl.InnerText = $valueStr
						Info "Modified $xmlTag '$elemName'.$changeProp = $valueStr"
						$script:modifyCount++
					} else {
						# create-if-missing: известное свойство создаём в позиции; неизвестное → ошибка (опечатка)
						if ($script:knownChildProps -notcontains $changeProp) {
							Write-Error "modify: неизвестное свойство '$changeProp' у $xmlTag '$elemName' (опечатка?)"
							exit 1
						}
						$valueStr = Get-ChildPropValue $xmlTag $changeProp $changeValue
						$newNodes = Import-Fragment "<$changeProp>$(Esc-XmlText $valueStr)</$changeProp>"
						if ($newNodes.Count -gt 0) {
							Insert-PropertyInOrder $propsEl $newNodes[0] $script:attrPropOrder $changeProp
							Info "Created $xmlTag '$elemName'.$changeProp = $valueStr"
							$script:modifyCount++
						}
					}
				}
			}
		}
	}
}

function Process-Modify($modifyDef) {
	$modifyDef.PSObject.Properties | ForEach-Object {
		$rawKey = $_.Name
		$value = $_.Value
		$childType = Resolve-ChildTypeKey $rawKey

		if (-not $childType) {
			Die "Unknown modify child type: $rawKey"
		}

		if ($childType -eq "properties") {
			Modify-Properties $value
		} else {
			Modify-ChildElements $value $childType
		}
	}
}

# ============================================================
# Section 12.5: Complex property helpers
# ============================================================

# Прощающий ввод MDObjectRef-путей: русские корни метаданных → английские + ссылочные формы
# ("CatalogRef.Валюты"/"СправочникСсылка.Валюты" → "Catalog.Валюты"). MDObjectRef ссылается на ОБЪЕКТ
# метаданных, а не на тип ссылки; вида метаданных, оканчивающегося на Ref, не существует → схлопывание
# однозначно. Виды стоят на ЧЁТНЫХ позициях (0,2,4…), имена (нечётные) не трогаем. Канонические
# английские пути неизменны (в мапе только неканонические ключи). Зеркало meta-compile.
$script:mdRefRoots = @{
	'справочник'='Catalog'; 'документ'='Document'; 'перечисление'='Enum'; 'константа'='Constant';
	'регистрсведений'='InformationRegister'; 'регистрнакопления'='AccumulationRegister';
	'регистрбухгалтерии'='AccountingRegister'; 'регистррасчета'='CalculationRegister'; 'регистррасчёта'='CalculationRegister';
	'плансчетов'='ChartOfAccounts'; 'планвидовхарактеристик'='ChartOfCharacteristicTypes';
	'планвидоврасчета'='ChartOfCalculationTypes'; 'планвидоврасчёта'='ChartOfCalculationTypes';
	'планобмена'='ExchangePlan'; 'бизнеспроцесс'='BusinessProcess'; 'задача'='Task';
	'журналдокументов'='DocumentJournal'; 'отчет'='Report'; 'отчёт'='Report'; 'обработка'='DataProcessor';
	'табличнаячасть'='TabularSection'; 'реквизит'='Attribute'; 'измерение'='Dimension'; 'ресурс'='Resource';
	'стандартныйреквизит'='StandardAttribute'; 'значениеперечисления'='EnumValue'; 'команда'='Command';
	'признакучета'='AccountingFlag'; 'признакучёта'='AccountingFlag';
	'catalogref'='Catalog'; 'documentref'='Document'; 'enumref'='Enum';
	'chartofaccountsref'='ChartOfAccounts'; 'chartofcharacteristictypesref'='ChartOfCharacteristicTypes';
	'chartofcalculationtypesref'='ChartOfCalculationTypes'; 'exchangeplanref'='ExchangePlan';
	'businessprocessref'='BusinessProcess'; 'taskref'='Task';
	'справочникссылка'='Catalog'; 'документссылка'='Document'; 'перечислениессылка'='Enum';
	'плансчетовссылка'='ChartOfAccounts'; 'планвидовхарактеристикссылка'='ChartOfCharacteristicTypes';
	'планвидоврасчетассылка'='ChartOfCalculationTypes'; 'планвидоврасчётассылка'='ChartOfCalculationTypes';
	'планобменассылка'='ExchangePlan'; 'бизнеспроцессссылка'='BusinessProcess'; 'задачассылка'='Task'
}
# $defaultRoot — корень для ГОЛОГО имени без точки (owners: "Валюты" → "Catalog.Валюты").
function Normalize-MDObjectRef {
	param([string]$ref, [string]$defaultRoot)
	if (-not $ref) { return $ref }
	if (-not $ref.Contains('.')) {
		if ($defaultRoot) { return "$defaultRoot.$ref" }
		return $ref
	}
	$parts = $ref -split '\.'
	for ($k = 0; $k -lt $parts.Count; $k += 2) {
		$t = $script:mdRefRoots[$parts[$k].ToLower()]
		if ($t) { $parts[$k] = $t }
	}
	return ($parts -join '.')
}

# mdref — значения списка суть MDObjectRef-пути → прогоняем через Normalize-MDObjectRef.
# root — корень для голого имени без точки.
# types — у каких объектов свойство есть (Properties выгрузок ERP, БП, УТ, УНФ).
# adopted — у каких заимствованных объектов расширение может менять свойство (8.3.27): прочие
# списки платформа либо контролирует на равенство основной конфигурации (Owners, RegisteredDocuments —
# расширение не применяется), либо молча выбрасывает при загрузке.
$script:refObjectTypes = @('Catalog','Document','ChartOfAccounts','ChartOfCalculationTypes','ChartOfCharacteristicTypes','ExchangePlan','BusinessProcess','Task')
$script:complexPropertyMap = @{
	"Owners"          = @{ tag = "xr:Item"; attr = 'xsi:type="xr:MDObjectRef"'; mdref = $true; root = 'Catalog'; types = @('Catalog') }
	"RegisterRecords" = @{ tag = "xr:Item"; attr = 'xsi:type="xr:MDObjectRef"'; mdref = $true; types = @('Document','Sequence'); adopted = @('Document') }
	"BasedOn"         = @{ tag = "xr:Item"; attr = 'xsi:type="xr:MDObjectRef"'; mdref = $true; types = $script:refObjectTypes }
	"InputByString"   = @{ tag = "xr:Field"; attr = $null; types = $script:refObjectTypes }
	"DataLockFields"      = @{ tag = "xr:Field"; attr = $null; expand = $true; types = $script:refObjectTypes }
	"RegisteredDocuments" = @{ tag = "xr:Item"; attr = 'xsi:type="xr:MDObjectRef"'; mdref = $true; types = @('DocumentJournal') }
}

# Известные свойства объекта (union по корпусу acc+erp 8.3.24) — allowlist для modify-property.
# Известное отсутствующее свойство create-if-missing создаётся; неизвестное (опечатка) → ошибка.
$script:knownObjectProps = @(
	'ActionPeriod','ActionPeriodUse','Addressing','AutoOrderByCode','Autonumbering','AuxiliaryChoiceForm',
	'AuxiliaryFolderChoiceForm','AuxiliaryFolderForm','AuxiliaryForm','AuxiliaryListForm','AuxiliaryObjectForm',
	'AuxiliaryRecordForm','AuxiliarySettingsForm','BaseCalculationTypes','BasePeriod','BasedOn',
	'CharacteristicExtValues','Characteristics','ChartOfAccounts','ChartOfCalculationTypes','CheckUnique',
	'ChoiceDataGetModeOnInputByString','ChoiceFoldersAndItems','ChoiceForm','ChoiceHistoryOnInput','ChoiceMode',
	'ChoiceParameterLinks','ChoiceParameters','CodeAllowedLength','CodeLength','CodeMask','CodeSeries','CodeType',
	'Comment','Correspondence','CreateOnInput','CreateTaskInPrivilegedMode','CurrentPerformer','DataHistory',
	'DataLockControlMode','DataLockFields','DefaultChoiceForm','DefaultFolderChoiceForm','DefaultFolderForm',
	'DefaultForm','DefaultListForm','DefaultObjectForm','DefaultPresentation','DefaultRecordForm','DefaultSettingsForm',
	'DefaultVariantForm','DependenceOnCalculationTypes','DescriptionLength','DistributedInfoBase','EditFormat',
	'EditType','EnableTotalsSliceFirst','EnableTotalsSliceLast','EnableTotalsSplitting',
	'ExecuteAfterWriteDataHistoryVersionProcessing','Explanation','ExtDimensionTypes','ExtendedEdit',
	'ExtendedListPresentation','ExtendedObjectPresentation','ExtendedPresentation','ExtendedRecordPresentation',
	'FillChecking','FoldersOnTop','Format','FullTextSearch','FullTextSearchOnInputByString','Hierarchical',
	'HierarchyType','IncludeConfigurationExtensions','IncludeHelpInContents','InformationRegisterPeriodicity',
	'InputByString','LevelCount','LimitLevelCount','LinkByType','ListPresentation','MainAddressingAttribute',
	'MainDataCompositionSchema','MainFilterOnPeriod','MarkNegatives','Mask','MaxExtDimensionCount','MaxValue',
	'MinValue','MultiLine','Name','NumberAllowedLength','NumberLength','NumberPeriodicity','NumberType','Numerator',
	'ObjectPresentation','OrderLength','Owners','PasswordMode','PeriodAdjustmentLength','Periodicity',
	'PostInPrivilegedMode','Posting','PredefinedDataUpdate','QuickChoice','RealTimePosting','RecordPresentation',
	'RegisterRecords','RegisterRecordsDeletion','RegisterRecordsWritingOnPost','RegisterType','RegisteredDocuments',
	'Schedule','ScheduleDate','ScheduleValue','SearchStringModeOnInputByString','SequenceFilling','SettingsStorage',
	'StandardAttributes','StandardTabularSections','SubordinationUse','Synonym','Task','TaskNumberAutoPrefix',
	'ToolTip','Type','UnpostInPrivilegedMode','UpdateDataHistoryImmediatelyAfterWrite','UseStandardCommands',
	'VariantsStorage','WriteMode'
)

# Свойства объекта типа LocalStringType (XSD MDClasses) — modify-property пишет их многоязычной строкой.
$script:localStringObjectProps = @(
	'Synonym','ToolTip','Explanation','ObjectPresentation','ExtendedObjectPresentation','ListPresentation',
	'ExtendedListPresentation','RecordPresentation','ExtendedRecordPresentation','ExtendedPresentation',
	'Format','EditFormat'
)

# Известные свойства дочерних элементов (union Attribute/Dimension/Resource по корпусу) — allowlist default-ветки
# modify-attribute/-dimension/-resource.
$script:knownChildProps = @(
	'AccountingFlag','Balance','BaseDimension','ChoiceFoldersAndItems','ChoiceForm','ChoiceHistoryOnInput',
	'ChoiceParameterLinks','ChoiceParameters','Comment','CreateOnInput','DataHistory','DenyIncompleteValues',
	'DocumentMap','EditFormat','ExtDimensionAccountingFlag','ExtendedEdit','FillChecking','FillFromFillingValue',
	'FillValue','Format','FullTextSearch','Indexing','LinkByType','MainFilter','MarkNegatives','Mask','Master',
	'MaxValue','MinValue','MultiLine','Name','PasswordMode','QuickChoice','RegisterRecordsMap','ScheduleLink',
	'Synonym','ToolTip','Type','Use','UseInTotals'
)

# Ключи веток modify дочернего элемента в их написании. Стоят перед knownChildProps: при канонизации
# первый выигрывает, и Name уходит в ветку переименования name, а не в скалярную.
$script:childModifyKeys = @(
	'add','remove','modify','name','type','type+','synonym','Format','EditFormat','ToolTip','ChoiceForm','MinValue','MaxValue',
	'LinkByType','ChoiceParameterLinks','ChoiceParameters','FillValue'
)

# Канонический порядок свойств реквизита (последовательность Build-AttributeFragment) — для вставки в позицию.
# Порядок 1С терпит (cert), но держим канонический для консистентности с meta-compile.
$script:attrPropOrder = @(
	'Name','Synonym','Comment','Type','PasswordMode','Format','EditFormat','ToolTip','MarkNegatives','Mask',
	'MultiLine','ExtendedEdit','MinValue','MaxValue','FillFromFillingValue','FillValue','FillChecking',
	'ChoiceFoldersAndItems','ChoiceParameterLinks','ChoiceParameters','QuickChoice','CreateOnInput','ChoiceForm',
	'LinkByType','ChoiceHistoryOnInput','Use','Indexing','FullTextSearch','DataHistory'
)

# Вставить новый элемент свойства в Properties в канонической позиции (по orderArray); если свойства нет в
# orderArray (или orderArray пуст) — append. Порядок 1С терпит, канонический — для консистентности/снапшотов.
function Insert-PropertyInOrder($propsEl, $newNode, $orderArray, $propName) {
	$childIndent = "$(Get-ChildIndent $propsEl)"
	$refNode = $null
	$idx = if ($orderArray) { [array]::IndexOf($orderArray, $propName) } else { -1 }
	if ($idx -ge 0) {
		foreach ($ch in $propsEl.ChildNodes) {
			if ($ch.NodeType -eq 'Element') {
				$ci = [array]::IndexOf($orderArray, $ch.LocalName)
				if ($ci -gt $idx) { $refNode = $ch; break }
			}
		}
	}
	Insert-BeforeElement $propsEl $newNode $refNode $childIndent
}

# Заменить существующий элемент свойства реквизита новым фрагментом (по образцу ветки type),
# либо создать в канонической позиции, если его нет. Возвращает $true при успехе.
function Set-AttrPropertyElement($propsEl, $propName, $fragmentXml) {
	$newNodes = Import-Fragment $fragmentXml
	if ($newNodes.Count -eq 0) { return $false }
	$existing = $null
	foreach ($ch in $propsEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq $propName) { $existing = $ch; break }
	}
	if ($existing) {
		# InsertBefore+RemoveChild сохраняет ведущий/хвостовой whitespace позиции existing
		# (InsertAfter+Remove-NodeWithWhitespace склеил бы: удаляет ведущий ws как отдельный узел).
		$propsEl.InsertBefore($newNodes[0], $existing) | Out-Null
		$propsEl.RemoveChild($existing) | Out-Null
	} else {
		Insert-PropertyInOrder $propsEl $newNodes[0] $script:attrPropOrder $propName
	}
	return $true
}

# MinValue/MaxValue — типизированное значение (порт Emit-MinMaxValue): nil / xs:string / xs:decimal.
function Build-MinMaxValueXml([string]$tag, $val) {
	if ($null -eq $val -or "$val" -eq '') { return "<$tag xsi:nil=`"true`"/>" }
	$t = if ($val -is [string]) { 'xs:string' } else { 'xs:decimal' }
	return "<$tag xsi:type=`"$t`">$(Esc-XmlText "$val")</$tag>"
}

# --- Порт из meta-compile: развёртка путей данных + связи выбора / тип по ссылке (structural modify) ---

# Свойство из dict/PSCustomObject по списку синонимов (первый найденный, иначе $null).
function Get-ChElProp($obj, [string[]]$names) {
	if ($null -eq $obj) { return $null }
	foreach ($n in $names) {
		if ($obj -is [System.Collections.IDictionary]) { if ($obj.Contains($n)) { return $obj[$n] } }
		elseif ($obj.PSObject -and $obj.PSObject.Properties[$n]) { return $obj.PSObject.Properties[$n].Value }
	}
	return $null
}

# Стандартный реквизит рус/англ → английский (для Catalog/Document); использует существующие reserved-карты.
function Resolve-StdAttrEn([string]$name) {
	$ctx = switch ("$script:objType") { 'Catalog' { 'catalog' } 'Document' { 'document' } default { $null } }
	if (-not $ctx) { return $null }
	$stdSet = $script:reservedByContext[$ctx]
	foreach ($en in $stdSet) {
		$ru = $script:reservedAttrNames[$en]
		if (($name -ieq $en) -or ($ru -and $name -ieq $ru)) { return $en }
	}
	return $null
}

# Прощающий ввод пути данных: короткое имя реквизита → полный путь объекта (порт Expand-DataPath).
function Expand-DataPath([string]$dp) {
	if (-not $dp) { return $dp }
	$s = "$dp"
	if ($s -match '[:/]') { return $s }
	if ($s -match '^-?\d+$') { return $s }
	if ($s -match '^(StandardAttribute|Attribute)\.') { return "$($script:objType).$($script:objName).$s" }
	if (-not $s.Contains('.')) {
		$en = Resolve-StdAttrEn $s
		if ($en) { return "$($script:objType).$($script:objName).StandardAttribute.$en" }
		return "$($script:objType).$($script:objName).Attribute.$s"
	}
	return $s
}

# Shorthand "name=path" | "name=path:Clear|DontChange" → {name, dataPath, valueChange?}.
function ConvertFrom-ChLinkShorthand([string]$s) {
	$eq = $s.IndexOf('=')
	if ($eq -lt 0) { return @{ name = $s.Trim() } }
	$o = @{ name = $s.Substring(0, $eq).Trim() }; $rest = $s.Substring($eq + 1).Trim()
	if ($rest -match '^(.*):(?i:(Clear|DontChange|очистить|неизменять))$') { $o['dataPath'] = $matches[1].Trim(); $o['valueChange'] = $matches[2] }
	else { $o['dataPath'] = $rest }
	return $o
}

# LinkByType — {dataPath, linkItem?} (порт Emit-LinkByType). Строка → dataPath, linkItem=0.
function Build-LinkByTypeXml([string]$indent, $spec) {
	if (-not $spec) { return "$indent<LinkByType/>" }
	if ($spec -is [string]) { $dp = "$spec"; $li = 0 }
	else {
		$dp = "$(Get-ChElProp $spec @('dataPath','path','путь'))"
		$liRaw = Get-ChElProp $spec @('linkItem','элементСвязи')
		$li = if ($null -ne $liRaw) { $liRaw } else { 0 }
	}
	if (-not $dp) { return "$indent<LinkByType/>" }
	$dp = Expand-DataPath $dp
	$lines = @(
		"$indent<LinkByType>"
		"$indent`t<xr:DataPath>$(Esc-XmlText "$dp")</xr:DataPath>"
		"$indent`t<xr:LinkItem>$li</xr:LinkItem>"
		"$indent</LinkByType>"
	)
	return $lines -join "`r`n"
}

# ChoiceParameterLinks — [{name, dataPath, valueChange?}] (порт Emit-ChoiceParameterLinks). valueChange дефолт Clear.
function Build-ChoiceParameterLinksXml([string]$indent, $cpl) {
	if (-not $cpl -or @($cpl).Count -eq 0) { return "$indent<ChoiceParameterLinks/>" }
	$sb = New-Object System.Text.StringBuilder
	$sb.Append("$indent<ChoiceParameterLinks>") | Out-Null
	foreach ($lk in @($cpl)) {
		if ($lk -is [string]) { $lk = ConvertFrom-ChLinkShorthand $lk }
		$name = Get-ChElProp $lk @('name','имя')
		$dp = Expand-DataPath (Get-ChElProp $lk @('dataPath','path','путь'))
		$vcRaw = Get-ChElProp $lk @('valueChange','режимИзменения')
		$vc = 'Clear'
		if ($vcRaw) {
			$vc = switch -Regex ("$vcRaw".ToLower()) {
				'^(clear|очистить|очистка)$'             { 'Clear'; break }
				'^(dontchange|неизменять|неменять|нет)$' { 'DontChange'; break }
				default                                  { Normalize-EnumValue "ValueChange" "$vcRaw" }
			}
		}
		$sb.Append("`r`n$indent`t<xr:Link>") | Out-Null
		$sb.Append("`r`n$indent`t`t<xr:Name>$(Esc-XmlText "$name")</xr:Name>") | Out-Null
		$sb.Append("`r`n$indent`t`t<xr:DataPath xsi:type=`"xs:string`">$(Esc-XmlText "$dp")</xr:DataPath>") | Out-Null
		$sb.Append("`r`n$indent`t`t<xr:ValueChange>$vc</xr:ValueChange>") | Out-Null
		$sb.Append("`r`n$indent`t</xr:Link>") | Out-Null
	}
	$sb.Append("`r`n$indent</ChoiceParameterLinks>") | Out-Null
	return $sb.ToString()
}

# --- Порт из meta-compile: значения параметров выбора (ChoiceParameters) ---

$script:fillRefRoots = @{
	'перечисление'='Enum'; 'справочник'='Catalog'; 'документ'='Document';
	'плансчетов'='ChartOfAccounts'; 'планвидовхарактеристик'='ChartOfCharacteristicTypes';
	'планвидоврасчета'='ChartOfCalculationTypes'; 'планвидоврасчёта'='ChartOfCalculationTypes';
	'планобмена'='ExchangePlan'; 'бизнеспроцесс'='BusinessProcess'; 'задача'='Task';
	'enum'='Enum'; 'catalog'='Catalog'; 'document'='Document'; 'chartofaccounts'='ChartOfAccounts';
	'chartofcharacteristictypes'='ChartOfCharacteristicTypes'; 'chartofcalculationtypes'='ChartOfCalculationTypes';
	'exchangeplan'='ExchangePlan'; 'businessprocess'='BusinessProcess'; 'task'='Task'
}
$script:fillEmptyRefWords = @('emptyref','пустаяссылка')
$script:fillEnumValWords  = @('enumvalue','значениеперечисления')
$script:accountTypeValues = @('Active','Passive','ActivePassive')
$script:fillRefKindRoot = @{
	'catalogref'='Catalog'; 'documentref'='Document'; 'enumref'='Enum';
	'chartofaccountsref'='ChartOfAccounts'; 'chartofcharacteristictypesref'='ChartOfCharacteristicTypes';
	'chartofcalculationtypesref'='ChartOfCalculationTypes'; 'exchangeplanref'='ExchangePlan';
	'businessprocessref'='BusinessProcess'; 'taskref'='Task'
}

function ConvertTo-ChScalar([string]$s) {
	$t = "$s".Trim()
	if ($t -match '^(?i:true|истина)$')  { return $true }
	if ($t -match '^(?i:false|ложь)$') { return $false }
	if ($t -match '^-?\d+$')       { return [int]$t }
	if ($t -match '^-?\d+\.\d+$')  { return [double]::Parse($t, [System.Globalization.CultureInfo]::InvariantCulture) }
	return $t
}

function Format-FillNum($n) {
	if ($n -is [double] -or $n -is [decimal]) { return $n.ToString([System.Globalization.CultureInfo]::InvariantCulture) }
	return "$n"
}

function Normalize-FillRef([string]$s) {
	if ([string]::IsNullOrEmpty($s)) { return $null }
	if ($s -match '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\.[0-9a-fA-F-]+$') { return $s }
	$parts = $s -split '\.'
	if ($parts.Count -lt 2) { return $null }
	$root = $script:fillRefRoots[$parts[0].ToLower()]
	if (-not $root) { return $null }
	$typeName = $parts[1]
	if ($root -eq 'Enum') {
		if ($parts.Count -eq 2) { return $null }
		if ($parts.Count -eq 3) {
			if ($script:fillEmptyRefWords -contains $parts[2].ToLower()) { return "Enum.$typeName.EmptyRef" }
			return "Enum.$typeName.EnumValue.$($parts[2])"
		}
		$member = $parts[2]
		if ($script:fillEnumValWords -contains $member.ToLower()) { $rest = $parts[3..($parts.Count-1)] -join '.' }
		else { $rest = $parts[2..($parts.Count-1)] -join '.' }
		return "Enum.$typeName.EnumValue.$rest"
	}
	$tail = @($parts[1..($parts.Count-1)])
	for ($i = 0; $i -lt $tail.Count; $i++) {
		if ($script:fillEmptyRefWords -contains $tail[$i].ToLower()) { $tail[$i] = 'EmptyRef' }
	}
	return "$root." + ($tail -join '.')
}

function Expand-ChoiceRefValue([string]$value, [string]$typeStr) {
	if (-not $typeStr) { return $null }
	$t = Resolve-TypeStr $typeStr
	$root = $null; $tn = $null
	if ($t -match '^(\w+Ref)\.(.+)$') { $root = $script:fillRefKindRoot[$Matches[1].ToLower()]; $tn = $Matches[2] }
	elseif ($t -match '^([^.]+)\.(.+)$') { $root = $script:fillRefRoots[$Matches[1].ToLower()]; $tn = $Matches[2] }
	if (-not $root) { return $null }
	if ($script:fillEmptyRefWords -contains "$value".ToLower()) { return "$root.$tn.EmptyRef" }
	if ($root -eq 'Enum') { return "Enum.$tn.EnumValue.$value" }
	return "$root.$tn.$value"
}

function Normalize-ChoiceValue($value) {
	if ($value -is [bool]) { return @{ XsiType='xs:boolean'; Text=$(if ($value) { 'true' } else { 'false' }) } }
	if ($value -is [int] -or $value -is [long] -or $value -is [double] -or $value -is [decimal]) {
		return @{ XsiType='xs:decimal'; Text=(Format-FillNum $value) }
	}
	$s = "$value"
	if ($s -eq '') { return @{ XsiType='xs:string'; Text='' } }
	if ($s -match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$') { return @{ XsiType='xs:dateTime'; Text=$s } }
	$ref = Normalize-FillRef $s
	if ($ref) { return @{ XsiType='xr:DesignTimeRef'; Text=$ref } }
	if ($script:accountTypeValues -contains $s) { return @{ XsiType='ent:AccountType'; Text=$s } }
	return @{ XsiType='xs:string'; Text=$s }
}

function Normalize-ChoiceValueT($value, [string]$typeStr) {
	if ($typeStr -and ($value -is [string]) -and (-not "$value".Contains('.'))) {
		$ex = Expand-ChoiceRefValue "$value" $typeStr
		if ($ex) { return @{ XsiType='xr:DesignTimeRef'; Text=$ex } }
	}
	return Normalize-ChoiceValue $value
}

function ConvertFrom-ChParamShorthand([string]$s) {
	$eq = $s.IndexOf('=')
	if ($eq -lt 0) { return @{ name = $s.Trim() } }
	$name = $s.Substring(0, $eq).Trim(); $rest = $s.Substring($eq + 1)
	if ($rest -match ',') {
		$vals = @(); foreach ($p in ($rest -split ',')) { $vals += ,(ConvertTo-ChScalar $p) }
		return @{ name = $name; value = $vals }
	}
	return @{ name = $name; value = (ConvertTo-ChScalar $rest) }
}

# ChoiceParameters — [{name, type?, value?}] (порт Emit-ChoiceParameters). Значение на app:value (xsi:type=тип);
# массив → v8:FixedArray с v8:Value; без value → nil. Требует xmlns:app в Import-Fragment.
function Build-ChoiceParametersXml([string]$indent, $cp) {
	if (-not $cp -or @($cp).Count -eq 0) { return "$indent<ChoiceParameters/>" }
	$sb = New-Object System.Text.StringBuilder
	$sb.Append("$indent<ChoiceParameters>") | Out-Null
	foreach ($item in @($cp)) {
		if ($item -is [string]) { $item = ConvertFrom-ChParamShorthand $item }
		$name = Get-ChElProp $item @('name','имя')
		$ptype = Get-ChElProp $item @('type','тип')
		$hasVal = $false; $val = $null
		if ($item -is [System.Collections.IDictionary]) {
			if ($item.Contains('value')) { $hasVal = $true; $val = $item['value'] }
			elseif ($item.Contains('значение')) { $hasVal = $true; $val = $item['значение'] }
		} elseif ($item.PSObject) {
			if ($item.PSObject.Properties['value']) { $hasVal = $true; $val = $item.PSObject.Properties['value'].Value }
			elseif ($item.PSObject.Properties['значение']) { $hasVal = $true; $val = $item.PSObject.Properties['значение'].Value }
		}
		$valIsArray = ($val -is [System.Array]) -or ($val -is [System.Collections.IList] -and $val -isnot [string])
		$sb.Append("`r`n$indent`t<app:item name=`"$(Esc-Xml "$name")`">") | Out-Null
		if (-not $hasVal) {
			$sb.Append("`r`n$indent`t`t<app:value xsi:nil=`"true`"/>") | Out-Null
		} elseif ($valIsArray) {
			$sb.Append("`r`n$indent`t`t<app:value xsi:type=`"v8:FixedArray`">") | Out-Null
			foreach ($v in $val) {
				$norm = Normalize-ChoiceValueT $v $ptype
				if ([string]::IsNullOrEmpty($norm.Text)) { $sb.Append("`r`n$indent`t`t`t<v8:Value xsi:type=`"$($norm.XsiType)`"/>") | Out-Null }
				else { $sb.Append("`r`n$indent`t`t`t<v8:Value xsi:type=`"$($norm.XsiType)`">$(Esc-XmlText $norm.Text)</v8:Value>") | Out-Null }
			}
			$sb.Append("`r`n$indent`t`t</app:value>") | Out-Null
		} else {
			$norm = Normalize-ChoiceValueT $val $ptype
			if ([string]::IsNullOrEmpty($norm.Text)) { $sb.Append("`r`n$indent`t`t<app:value xsi:type=`"$($norm.XsiType)`"/>") | Out-Null }
			else { $sb.Append("`r`n$indent`t`t<app:value xsi:type=`"$($norm.XsiType)`">$(Esc-XmlText $norm.Text)</app:value>") | Out-Null }
		}
		$sb.Append("`r`n$indent`t</app:item>") | Out-Null
	}
	$sb.Append("`r`n$indent</ChoiceParameters>") | Out-Null
	return $sb.ToString()
}

# --- Порт из meta-compile: явное значение заполнения (FillValue) ---

$script:fillBoolTrue  = @('true','истина','да')
$script:fillBoolFalse = @('false','ложь','нет')

function Esc-XmlText {
	param([string]$s)
	# Эскейп ТЕКСТА элемента: только & < > — кавычку и апостроф платформа держит сырыми.
	return $s.Replace('&','&amp;').Replace('<','&lt;').Replace('>','&gt;')
}

function Get-FillTypeCategory {
	param([string]$typeStr)
	if (-not $typeStr) { return 'String' }        # реквизит без типа → неквалифиц. строка
	if ($typeStr -match '\+') { return 'Other' }  # составной тип → nil-дефолт
	$t = Resolve-TypeStr $typeStr
	if ($t -match '^Boolean$')          { return 'Boolean' }
	$prim = Parse-PrimitiveType $t 10 0 10
	if ($prim -and -not $prim.Error) {
		if ($prim.Kind -ne 'Date') { return $prim.Kind }
		if ($prim.Fractions -ne 'Time') { return 'Date' }
	}
	return 'Other'                                 # ссылки, TypeSet, ValueStorage, … → nil-дефолт
}

function Expand-FillShortRef([string]$s, [string]$typeStr) {
	if (-not $typeStr) { return $null }
	if ($typeStr -match '\+') { return $null }
	$t = Resolve-TypeStr $typeStr
	if ($t -notmatch '^(\w+Ref)\.(.+)$') { return $null }
	$root = $script:fillRefKindRoot[$Matches[1].ToLower()]
	if (-not $root) { return $null }
	$typeName = $Matches[2]
	if ($script:fillEmptyRefWords -contains $s.ToLower()) { return "$root.$typeName.EmptyRef" }
	if ($root -eq 'Enum') { return "Enum.$typeName.EnumValue.$s" }
	return "$root.$typeName.$s"
}

function Resolve-FillValueSpec([string]$s, [string]$typeStr) {
	$cat = Get-FillTypeCategory $typeStr
	if ($s -eq '') { return @{ XsiType='xs:string'; Text='' } }
	if ($cat -eq 'String') { return @{ XsiType='xs:string'; Text=$s } }
	if ($cat -eq 'Boolean' -or ($script:fillBoolTrue -contains $s.ToLower()) -or ($script:fillBoolFalse -contains $s.ToLower())) {
		if ($script:fillBoolTrue  -contains $s.ToLower()) { return @{ XsiType='xs:boolean'; Text='true' } }
		if ($script:fillBoolFalse -contains $s.ToLower()) { return @{ XsiType='xs:boolean'; Text='false' } }
	}
	if ($cat -eq 'Number') { return @{ XsiType='xs:decimal'; Text=$s } }
	if ($cat -eq 'Date' -or $s -match '^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2})?$') {
		if ($s -match '^\d{4}-\d{2}-\d{2}$') { $s = "${s}T00:00:00" }
		return @{ XsiType='xs:dateTime'; Text=$s }
	}
	$ref = Normalize-FillRef $s
	if ($ref) { return @{ XsiType='xr:DesignTimeRef'; Text=$ref } }
	$short = Expand-FillShortRef $s $typeStr
	if ($short) { return @{ XsiType='xr:DesignTimeRef'; Text=$short } }
	return @{ XsiType='xs:string'; Text=$s }
}

# Извлечь тип реквизита из XML (<Type>/<v8:Type>) → DSL-typeStr для категоризации FillValue.
function Get-AttrTypeStrFromXml($propsEl) {
	$typeEl = $null
	foreach ($ch in $propsEl.ChildNodes) { if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'Type') { $typeEl = $ch; break } }
	if (-not $typeEl) { return "" }
	$mapped = @()
	foreach ($ch in $typeEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'Type') {
			$t = $ch.InnerText.Trim()
			$colon = $t.IndexOf(':'); if ($colon -ge 0) { $t = $t.Substring($colon + 1) }
			switch -Regex ($t) {
				'^string$'   { $mapped += 'String'; break }
				'^decimal$'  { $mapped += 'Number'; break }
				'^boolean$'  { $mapped += 'Boolean'; break }
				'^dateTime$' { $mapped += 'Date'; break }
				default      { $mapped += $t }
			}
		}
	}
	if ($mapped.Count -eq 0) { return "" }
	if ($mapped.Count -gt 1) { return ($mapped -join ' + ') }
	return $mapped[0]
}

# FillValue — явное значение (порт Emit-FillValue, ветка hasSpec). Маркеры {nil}/{emptyRef}; иначе по типу.
function Build-FillValueExplicitXml([string]$typeStr, $spec) {
	if ($null -eq $spec) { return "<FillValue xsi:nil=`"true`"/>" }
	if ($spec -is [bool]) { return "<FillValue xsi:type=`"xs:boolean`">$(if ($spec) { 'true' } else { 'false' })</FillValue>" }
	if ($spec -is [int] -or $spec -is [long] -or $spec -is [double] -or $spec -is [decimal]) { return "<FillValue xsi:type=`"xs:decimal`">$(Format-FillNum $spec)</FillValue>" }
	if (ConvertTo-DslBool (Get-ChElProp $spec @('nil')) 'nil' $false) { return "<FillValue xsi:nil=`"true`"/>" }
	if (ConvertTo-DslBool (Get-ChElProp $spec @('emptyRef','пустаяссылка')) 'emptyRef' $false) { return "<FillValue xsi:type=`"xr:DesignTimeRef`"/>" }
	$r = Resolve-FillValueSpec "$spec" $typeStr
	if ($r.Text -eq '' -and $r.XsiType -eq 'xs:string') { return "<FillValue xsi:type=`"xs:string`"/>" }
	return "<FillValue xsi:type=`"$($r.XsiType)`">$(Esc-XmlText $r.Text)</FillValue>"
}

# Прощающий ввод: ключ свойства в любом регистре сводим к каноническому имени из списка (первое
# совпадение без учёта регистра). Дальше работаем только с ним — в XML уходит имя тега, а не
# написание из входа. Неизвестное возвращается как есть — его отвергнет allowlist.
function Get-CanonicalName([string]$name, [string[]]$canon) {
	foreach ($c in $canon) { if ($c -eq $name) { return $c } }
	return $name
}

function Find-PropertyElement([string]$propName) {
	foreach ($child in $script:propertiesEl.ChildNodes) {
		if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $propName) {
			return $child
		}
	}
	return $null
}

# Объект заимствован в расширение.
function Test-ObjectAdopted {
	$bel = Find-PropertyElement 'ObjectBelonging'
	return [bool]($bel -and $bel.InnerText.Trim() -ceq 'Adopted')
}

# Для заимствованного объекта с собственными предопределёнными платформа требует
# PropertyState Predefined=Extended в InternalInfo (формат 2.19+).
function Ensure-PredefinedPropertyState {
	$ii = $null
	foreach ($ch in $script:objElement.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'InternalInfo') { $ii = $ch; break }
	}
	$objIndent = Get-ChildIndent $script:objElement
	$iiIndent = "$objIndent`t"
	if (-not $ii) {
		$fragXml = "$objIndent<InternalInfo>`r`n$iiIndent<xr:PropertyState>`r`n$iiIndent`t<xr:Property>Predefined</xr:Property>`r`n$iiIndent`t<xr:State>Extended</xr:State>`r`n$iiIndent</xr:PropertyState>`r`n$objIndent</InternalInfo>"
		$nodes = Import-Fragment $fragXml
		Insert-BeforeElement $script:objElement $nodes[0] $script:propertiesEl $objIndent
		return
	}

	$existing = $null
	$firstState = $null
	foreach ($ch in $ii.ChildNodes) {
		if ($ch.NodeType -ne 'Element' -or $ch.LocalName -ne 'PropertyState') { continue }
		if (-not $firstState) { $firstState = $ch }
		$pn = $null
		foreach ($gc in $ch.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq 'Property') { $pn = $gc.InnerText.Trim(); break }
		}
		if ($pn -ceq 'Predefined') { $existing = $ch; break }
	}
	if ($existing) {
		$state = $null
		foreach ($gc in $existing.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq 'State') { $state = $gc; break }
		}
		if ($state) { $state.InnerText = 'Extended' }
		else {
			$stIndent = Get-ChildIndent $existing
			$stNodes = Import-Fragment "$stIndent<xr:State>Extended</xr:State>"
			Insert-BeforeElement $existing $stNodes[0] $null $stIndent
		}
		return
	}

	$hasElements = $false
	foreach ($ch in $ii.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $hasElements = $true; break }
	}
	if (-not $hasElements) {
		$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$objIndent")
		$ii.AppendChild($closeWs) | Out-Null
	}
	$fragXml = "$iiIndent<xr:PropertyState>`r`n$iiIndent`t<xr:Property>Predefined</xr:Property>`r`n$iiIndent`t<xr:State>Extended</xr:State>`r`n$iiIndent</xr:PropertyState>"
	$nodes = Import-Fragment $fragXml
	Insert-BeforeElement $ii $nodes[0] $firstState $iiIndent
}

# --- Расширение типа (type+=) -------------------------------------------------------------

function Test-PropsAdopted($propsEl) {
	foreach ($ch in $propsEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'ObjectBelonging') {
			return ($ch.InnerText.Trim() -ceq 'Adopted')
		}
	}
	return $false
}

function Get-XmlSig($node) {
	if ($node -isnot [System.Xml.XmlElement]) {
		if ($null -eq $node.Value) { return "" }
		$t = $node.Value.Trim()
		if ($node.ParentNode -and $node.ParentNode.LocalName -in @('Type', 'TypeSet') -and $t -match '^(?!xs:|v8:)([A-Za-z_][\w.-]*):(.+)$') {
			return 'cfg:' + $Matches[2]
		}
		return $t
	}
	$parts = New-Object System.Collections.Generic.List[string]
	$parts.Add($node.LocalName)
	foreach ($ch in $node.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $parts.Add((Get-XmlSig $ch)) }
		elseif ($ch.NodeType -eq 'Text' -or $ch.NodeType -eq 'CDATA') {
			$t = $ch.Value.Trim()
			if ($t) { $parts.Add($t) }
		}
	}
	return ($parts -join '(') + ')'
}

function Get-TypeComponentSigsFromNodes($nodes) {
	$comps = New-Object System.Collections.Generic.List[string]
	$cur = $null
	foreach ($n in $nodes) {
		if (-not $n -or $n.NodeType -ne 'Element') { continue }
		$ln = $n.LocalName
		if ($ln -eq 'Type' -or $ln -eq 'TypeSet') {
			if ($null -ne $cur) { $comps.Add($cur) }
			$cur = Get-XmlSig $n
		} elseif (($ln -like '*Qualifiers') -and ($null -ne $cur)) {
			$cur = $cur + '|' + (Get-XmlSig $n)
		}
	}
	if ($null -ne $cur) { $comps.Add($cur) }
	return $comps.ToArray()
}

function Get-TypePartNodes([string]$part, [string]$indent) {
	$inner = Build-TypeContentXml $indent $part
	if (-not $inner) { return @() }
	$nodes = Import-Fragment $inner
	$out = @()
	foreach ($n in $nodes) { $out += $n }
	return $out
}

function Get-TypePartSig([string]$part) {
	$nodes = @(Get-TypePartNodes $part "")
	$sigs = @(Get-TypeComponentSigsFromNodes $nodes)
	return ($sigs -join '|')
}

function Split-TypeAddValue($value) {
	$parts = New-Object System.Collections.Generic.List[string]
	if ($value -is [System.Collections.IEnumerable] -and -not ($value -is [string])) {
		foreach ($v in $value) {
			$s = "$v".Trim()
			if (-not $s) { continue }
			foreach ($p in ($s -split '\s*\+\s*')) {
				$p = $p.Trim()
				if ($p) { $parts.Add($p) }
			}
		}
	} else {
		foreach ($p in ("$value" -split '\s*\+\s*')) {
			$p = $p.Trim()
			if ($p) { $parts.Add($p) }
		}
	}
	return $parts.ToArray()
}

function Get-NewTypeParts($parts, $existingSigs, [string]$label, [bool]$allowExistingBase = $false) {
	$seen = New-Object System.Collections.Generic.List[string]
	$existingBase = New-Object System.Collections.Generic.List[string]
	foreach ($s in @($existingSigs)) {
		$seen.Add($s)
		$bk = ($s -split '\|', 2)[0]
		if (-not $existingBase.Contains($bk)) { $existingBase.Add($bk) }
	}
	$newBase = New-Object System.Collections.Generic.List[string]
	$result = New-Object System.Collections.Generic.List[string]
	foreach ($p in @($parts)) {
		$sig = Get-TypePartSig $p
		if ($seen.Contains($sig)) {
			Warn "Type '$p' is already present in $label, skipping"
			continue
		}
		$bk = ($sig -split '\|', 2)[0]
		if ((-not $allowExistingBase) -and $existingBase.Contains($bk)) {
			Die "Type '$p': base type is already present in $label with different qualifiers — a TypeDescription allows one qualifier set per base type"
		}
		if ($newBase.Contains($bk)) {
			Die "Type '$p': base type is listed twice in type+ for $label with different qualifiers — specify it once"
		}
		$seen.Add($sig)
		$newBase.Add($bk)
		$result.Add($p)
	}
	return $result.ToArray()
}

function Ensure-TypeMultiState($ownerElement) {
	if ($script:formatRank -lt 219) {
		Die "Borrowed type extension requires format 2.19+ (file is $($script:formatVersion))"
	}
	$ii = $null
	foreach ($ch in $ownerElement.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'InternalInfo') { $ii = $ch; break }
	}
	$ownerIndent = Get-ChildIndent $ownerElement
	if (-not $ii) {
		$iiIndent = $ownerIndent
		$frag = "$iiIndent<InternalInfo>`r`n$iiIndent`t<xr:PropertyState>`r`n$iiIndent`t`t<xr:Property>Type</xr:Property>`r`n$iiIndent`t`t<xr:State>MultiState</xr:State>`r`n$iiIndent`t</xr:PropertyState>`r`n$iiIndent</InternalInfo>"
		$nodes = Import-Fragment $frag
		$propsRef = $null
		foreach ($ch in $ownerElement.ChildNodes) {
			if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'Properties') { $propsRef = $ch; break }
		}
		Insert-BeforeElement $ownerElement $nodes[0] $propsRef $iiIndent
		return
	}
	$existing = $null
	foreach ($ch in $ii.ChildNodes) {
		if ($ch.NodeType -ne 'Element' -or $ch.LocalName -ne 'PropertyState') { continue }
		$pn = $null
		foreach ($gc in $ch.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq 'Property') { $pn = $gc.InnerText.Trim(); break }
		}
		if ($pn -ceq 'Type') { $existing = $ch; break }
	}
	if ($existing) {
		$state = $null
		foreach ($gc in $existing.ChildNodes) {
			if ($gc.NodeType -eq 'Element' -and $gc.LocalName -eq 'State') { $state = $gc; break }
		}
		if ($state) {
			$oldState = $state.InnerText.Trim()
			if ($oldState -cne 'MultiState') {
				Warn "PropertyState Type was '$oldState' — changed to MultiState for type extension; review xr:CheckValue/xr:NotifyValue parts"
			}
			$state.InnerText = 'MultiState'
		}
		else {
			$stIndent = Get-ChildIndent $existing
			$stNodes = Import-Fragment "$stIndent<xr:State>MultiState</xr:State>"
			Insert-BeforeElement $existing $stNodes[0] $null $stIndent
		}
		return
	}
	$hasElements = $false
	foreach ($ch in $ii.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $hasElements = $true; break }
	}
	$iiIndent = if ($hasElements) { Get-ChildIndent $ii } else { "$ownerIndent`t" }
	$frag = "$iiIndent<xr:PropertyState>`r`n$iiIndent`t<xr:Property>Type</xr:Property>`r`n$iiIndent`t<xr:State>MultiState</xr:State>`r`n$iiIndent</xr:PropertyState>"
	$nodes = Import-Fragment $frag
	Insert-BeforeElement $ii $nodes[0] $null $iiIndent
}

function Test-ExtensionRootDir([string]$dir) {
	$cfg = Join-Path $dir 'Configuration.xml'
	if (-not (Test-Path -LiteralPath $cfg)) { return $false }
	try {
		$doc = New-Object System.Xml.XmlDocument
		$doc.Load($cfg)
		$cfgEl = $null
		foreach ($ch in $doc.DocumentElement.ChildNodes) {
			if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'Configuration') { $cfgEl = $ch; break }
		}
		if (-not $cfgEl) { return $false }
		foreach ($ch in $cfgEl.ChildNodes) {
			if ($ch.NodeType -ne 'Element' -or $ch.LocalName -ne 'Properties') { continue }
			foreach ($p in $ch.ChildNodes) {
				if ($p.NodeType -eq 'Element' -and ($p.LocalName -eq 'ObjectBelonging' -or $p.LocalName -eq 'ConfigurationExtensionPurpose')) { return $true }
			}
		}
	} catch { }
	return $false
}

function Get-ExtensionRoot([string]$path) {
	$dir = Split-Path -Parent $path
	for ($i = 0; $i -lt 12 -and $dir; $i++) {
		if (Test-ExtensionRootDir $dir) { return $dir }
		$parent = Split-Path -Parent $dir
		if (-not $parent -or $parent -eq $dir) { break }
		$dir = $parent
	}
	return $null
}

function Show-MissingRefTypeHints([string[]]$parts) {
	$root = Get-ExtensionRoot $resolvedPath
	if (-not $root) { return }
	$refMap = @{
		'CatalogRef' = @('Catalog', 'Catalogs')
		'DocumentRef' = @('Document', 'Documents')
		'EnumRef' = @('Enum', 'Enums')
		'ChartOfAccountsRef' = @('ChartOfAccounts', 'ChartsOfAccounts')
		'ChartOfCharacteristicTypesRef' = @('ChartOfCharacteristicTypes', 'ChartsOfCharacteristicTypes')
		'ChartOfCalculationTypesRef' = @('ChartOfCalculationTypes', 'ChartsOfCalculationTypes')
		'ExchangePlanRef' = @('ExchangePlan', 'ExchangePlans')
		'BusinessProcessRef' = @('BusinessProcess', 'BusinessProcesses')
		'BusinessProcessRoutePointRef' = @('BusinessProcess', 'BusinessProcesses')
		'TaskRef' = @('Task', 'Tasks')
		'DefinedType' = @('DefinedType', 'DefinedTypes')
		'Characteristic' = @('ChartOfCharacteristicTypes', 'ChartsOfCharacteristicTypes')
	}
	$seen = @{}
	foreach ($p in @($parts)) {
		$inner = Build-TypeContentXml "" $p
		if (-not $inner) { continue }
		foreach ($m in [regex]::Matches($inner, '<v8:(?:Type|TypeSet)\b[^>]*>(?:\w+:)?([A-Za-z]+)\.([^<\s]+)</v8:(?:Type|TypeSet)>')) {
			$kindRef = $m.Groups[1].Value
			$name = $m.Groups[2].Value
			if (-not $refMap.ContainsKey($kindRef)) { continue }
			$kind = $refMap[$kindRef][0]
			$dir = $refMap[$kindRef][1]
			$key = "$kind.$name"
			if ($seen.ContainsKey($key)) { continue }
			$seen[$key] = $true
			$file = Join-Path (Join-Path $root $dir) "$name.xml"
			if (-not (Test-Path -LiteralPath $file)) {
				Warn "Type $kindRef.$name requires $key in the extension — borrow it: cfe-borrow -Object $key -ConfigPath <source config>"
			}
		}
	}
}

function Add-TypeToTarget($ownerElement, $propsEl, $value, [bool]$isAdopted, [string]$label) {
	$parts = @(Split-TypeAddValue $value)
	if ($parts.Count -eq 0) { Die "type+: no types specified for $label" }
	$typeEl = $null
	foreach ($ch in $propsEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'Type') { $typeEl = $ch; break }
	}
	$typeIndent = Get-ChildIndent $propsEl

	if (-not $isAdopted) {
		$existingSigs = @()
		if ($typeEl) { $existingSigs = @(Get-TypeComponentSigsFromNodes $typeEl.ChildNodes) }
		$toAdd = @(Get-NewTypeParts $parts $existingSigs $label)
		if ($toAdd.Count -eq 0) { return $false }
		if (-not $typeEl) {
			$newNodes = Import-Fragment (Build-ValueTypeXml $typeIndent ($toAdd -join ' + '))
			if ($newNodes.Count -gt 0) { Insert-PropertyInOrder $propsEl $newNodes[0] $script:attrPropOrder 'Type' }
		} else {
			$hasChildren = @($typeEl.ChildNodes | Where-Object { $_.NodeType -eq 'Element' }).Count -gt 0
			$childIndent = if ($hasChildren) { Get-ChildIndent $typeEl } else { "$typeIndent`t" }
			foreach ($p in $toAdd) {
				foreach ($node in @(Get-TypePartNodes $p $childIndent)) {
					Insert-BeforeElement $typeEl $node $null $childIndent
				}
			}
		}
		Info "Added type(s) to ${label}: $($toAdd -join ', ')"
		Show-MissingRefTypeHints $toAdd
		return $true
	}

	$xsiNs = 'http://www.w3.org/2001/XMLSchema-instance'
	$isExtended = $typeEl -and ($typeEl.GetAttribute('type', $xsiNs) -match 'ExtendedProperty')
	if ($isExtended) {
		$extendEl = $null
		foreach ($ch in $typeEl.ChildNodes) {
			if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'ExtendValue') { $extendEl = $ch; break }
		}
		$existingSigs = @()
		if ($extendEl) { $existingSigs = @(Get-TypeComponentSigsFromNodes $extendEl.ChildNodes) }
		$toAdd = @(Get-NewTypeParts $parts $existingSigs $label)
		if ($toAdd.Count -eq 0) { return $false }
		if ($extendEl) {
			$hasChildren = @($extendEl.ChildNodes | Where-Object { $_.NodeType -eq 'Element' }).Count -gt 0
			$evChildIndent = if ($hasChildren) { Get-ChildIndent $extendEl } else { "$typeIndent`t`t" }
			foreach ($p in $toAdd) {
				foreach ($node in @(Get-TypePartNodes $p $evChildIndent)) {
					Insert-BeforeElement $extendEl $node $null $evChildIndent
				}
			}
		} else {
			$hasTypeChildren = @($typeEl.ChildNodes | Where-Object { $_.NodeType -eq 'Element' }).Count -gt 0
			$evIndent = if ($hasTypeChildren) { Get-ChildIndent $typeEl } else { "$typeIndent`t" }
			$innerIndent = "$evIndent`t"
			$innerLines = @()
			foreach ($p in $toAdd) { $innerLines += (Build-TypeContentXml $innerIndent $p) }
			$frag = "$evIndent<xr:ExtendValue xsi:type=`"v8:TypeDescription`">`r`n" + ($innerLines -join "`r`n") + "`r`n$evIndent</xr:ExtendValue>"
			$evNodes = Import-Fragment $frag
			$ref = $null
			foreach ($ch in $typeEl.ChildNodes) {
				if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'NotifyValue') { $ref = $ch; break }
			}
			Insert-BeforeElement $typeEl $evNodes[0] $ref $evIndent
		}
	} else {
		$existingSigs = @()
		if ($typeEl) { $existingSigs = @(Get-TypeComponentSigsFromNodes $typeEl.ChildNodes) }
		$toAdd = @(Get-NewTypeParts $parts $existingSigs $label $true)
		if ($toAdd.Count -eq 0) { return $false }
		$innerIndent = "$typeIndent`t`t"
		$innerLines = @()
		foreach ($p in $toAdd) { $innerLines += (Build-TypeContentXml $innerIndent $p) }
		$frag = "$typeIndent<Type xsi:type=`"xr:ExtendedProperty`">`r`n$typeIndent`t<xr:ExtendValue xsi:type=`"v8:TypeDescription`">`r`n" + ($innerLines -join "`r`n") + "`r`n$typeIndent`t</xr:ExtendValue>`r`n$typeIndent</Type>"
		$nodes = Import-Fragment $frag
		if ($typeEl) {
			$propsEl.InsertBefore($nodes[0], $typeEl) | Out-Null
			$propsEl.RemoveChild($typeEl) | Out-Null
		} else {
			Insert-PropertyInOrder $propsEl $nodes[0] $script:attrPropOrder 'Type'
		}
	}
	Ensure-TypeMultiState $ownerElement
	Info "Extended type of ${label}: +$($toAdd -join ', ')"
	Show-MissingRefTypeHints $toAdd
	return $true
}

# Элемент свойства-списка. Свойство, которого у типа объекта нет, — ошибка (раньше на справочнике
# add-registerRecord тихо не делал ничего). У заимствованного объекта расширения в Properties только
# изменённые свойства, поэтому отсутствующий элемент при $create создаём (в конец, как Modify-Properties);
# у обычного объекта выгрузка содержит все свойства, и отсутствие элемента — ошибка.
function Get-ListPropertyElement([string]$propName, [bool]$create) {
	$mapEntry = $script:complexPropertyMap[$propName]
	if ($mapEntry -and $mapEntry.types -cnotcontains $script:objType) {
		Die "Свойство '$propName' не применимо к $($script:objType)"
	}
	$belonging = Find-PropertyElement 'ObjectBelonging'
	$isAdopted = $belonging -and $belonging.InnerText -ceq 'Adopted'
	if ($isAdopted -and $mapEntry.adopted -cnotcontains $script:objType) {
		Die "Свойство '$propName' заимствованного объекта $($script:objType).$($script:objName) расширение не меняет — значение берётся из основной конфигурации"
	}
	$propEl = Find-PropertyElement $propName
	if ($propEl) { return $propEl }
	if (-not $isAdopted) {
		Die "В Properties объекта $($script:objType).$($script:objName) нет элемента '$propName' — файл не из выгрузки платформы?"
	}
	if (-not $create) { return $null }
	$newNodes = Import-Fragment "<$propName/>"
	Insert-PropertyInOrder $script:propertiesEl $newNodes[0] $null $propName
	return $newNodes[0]
}

function Get-ComplexPropertyValues([System.Xml.XmlElement]$propEl) {
	$values = @()
	foreach ($child in $propEl.ChildNodes) {
		if ($child.NodeType -eq 'Element') {
			$values += $child.InnerText.Trim()
		}
	}
	return $values
}

function Add-ComplexPropertyItem([string]$propertyName, [string[]]$values) {
	$mapEntry = $script:complexPropertyMap[$propertyName]
	if (-not $mapEntry) { Die "Unknown complex property: $propertyName" }
	if ($mapEntry.expand) { $values = @($values | ForEach-Object { Expand-DataPath "$_" }) }
	if ($mapEntry.mdref) { $values = @($values | ForEach-Object { Normalize-MDObjectRef "$_" $mapEntry.root }) }

	$propEl = Get-ListPropertyElement $propertyName $true

	# Get existing values to check duplicates
	$existing = Get-ComplexPropertyValues $propEl

	$indent = Get-ChildIndent $script:propertiesEl
	$childIndent = "$indent`t"

	# Check if element is self-closing (empty)
	$isEmpty = $true
	foreach ($ch in $propEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $isEmpty = $false; break }
	}

	# If self-closing / empty, add closing whitespace
	if ($isEmpty -and $propEl.ChildNodes.Count -eq 0) {
		$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$indent")
		$propEl.AppendChild($closeWs) | Out-Null
	}

	foreach ($val in $values) {
		if ($val -in $existing) {
			Warn "$propertyName already contains '$val', skipping"
			continue
		}
		$tag = $mapEntry.tag
		$attrStr = $mapEntry.attr
		if ($attrStr) {
			$fragXml = "<$tag $attrStr>$(Esc-XmlText $val)</$tag>"
		} else {
			$fragXml = "<$tag>$(Esc-XmlText $val)</$tag>"
		}
		$nodes = Import-Fragment $fragXml
		foreach ($node in $nodes) {
			Insert-BeforeElement $propEl $node $null $childIndent
		}
		Info "Added $propertyName item: $val"
		$script:addCount++
	}
}

function Remove-ComplexPropertyItem([string]$propertyName, [string[]]$values) {
	$mapEntry = $script:complexPropertyMap[$propertyName]
	if ($mapEntry -and $mapEntry.expand) { $values = @($values | ForEach-Object { Expand-DataPath "$_" }) }
	if ($mapEntry -and $mapEntry.mdref) { $values = @($values | ForEach-Object { Normalize-MDObjectRef "$_" $mapEntry.root }) }
	$propEl = Get-ListPropertyElement $propertyName $false
	if (-not $propEl) {
		Warn "Property element '$propertyName' not found in Properties"
		return
	}

	foreach ($val in $values) {
		$found = $false
		foreach ($child in @($propEl.ChildNodes)) {
			if ($child.NodeType -eq 'Element' -and $child.InnerText.Trim() -eq $val) {
				Remove-NodeWithWhitespace $child
				Info "Removed $propertyName item: $val"
				$script:removeCount++
				$found = $true
				break
			}
		}
		if (-not $found) {
			Warn "$propertyName item '$val' not found, skipping"
		}
	}

	# Collapse if empty
	$hasElements = $false
	foreach ($ch in $propEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element') { $hasElements = $true; break }
	}
	if (-not $hasElements) {
		while ($propEl.HasChildNodes) {
			$propEl.RemoveChild($propEl.FirstChild) | Out-Null
		}
	}
}

function Set-ComplexProperty([string]$propertyName, [string[]]$values) {
	$mapEntry = $script:complexPropertyMap[$propertyName]
	if (-not $mapEntry) { Die "Unknown complex property: $propertyName" }
	if ($mapEntry.expand) { $values = @($values | ForEach-Object { Expand-DataPath "$_" }) }
	if ($mapEntry.mdref) { $values = @($values | ForEach-Object { Normalize-MDObjectRef "$_" $mapEntry.root }) }

	# Пустой список на отсутствующем элементе: очищать нечего, пустой элемент не создаём
	$propEl = Get-ListPropertyElement $propertyName ($values.Count -gt 0)
	if (-not $propEl) { return }

	$indent = Get-ChildIndent $script:propertiesEl
	$childIndent = "$indent`t"

	# Remove all existing children
	while ($propEl.HasChildNodes) {
		$propEl.RemoveChild($propEl.FirstChild) | Out-Null
	}

	if ($values.Count -eq 0) {
		# Самозакрывающийся, как пишет платформа (и py-порт): после удаления детей XmlElement
		# остаётся в форме <X></X>, пока не выставить IsEmpty
		$propEl.IsEmpty = $true
		Info "Cleared $propertyName"
		$script:modifyCount++
		return
	}

	# Add closing whitespace
	$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$indent")
	$propEl.AppendChild($closeWs) | Out-Null

	# Add each value
	foreach ($val in $values) {
		$tag = $mapEntry.tag
		$attrStr = $mapEntry.attr
		if ($attrStr) {
			$fragXml = "<$tag $attrStr>$(Esc-XmlText $val)</$tag>"
		} else {
			$fragXml = "<$tag>$(Esc-XmlText $val)</$tag>"
		}
		$nodes = Import-Fragment $fragXml
		foreach ($node in $nodes) {
			Insert-BeforeElement $propEl $node $null $childIndent
		}
	}
	$count = $values.Count
	Info "Set $propertyName`: $count items"
	$script:modifyCount++
}

# ============================================================
# Section 13: Main processing
# ============================================================

# ============================================================
# Predefined data (Ext/Predefined.xml) — add предопределённых (Catalog/ChartOfCharacteristicTypes).
# Существующие <Item id=GUID> сохраняются побайтово (текстовый append), новые получают свежий GUID —
# инвариант «не менять id существующей сущности».
# ============================================================

$script:predefXsiTypeByObj = @{
	'Catalog' = 'CatalogPredefinedItems'
	'ChartOfCharacteristicTypes' = 'PlanOfCharacteristicKindPredefinedItems'
}

function Get-PredefinedPath {
	$objDir = Join-Path (Split-Path $resolvedPath) $script:objName
	return (Join-Path (Join-Path $objDir "Ext") "Predefined.xml")
}

function Get-ObjectCodeType {
	foreach ($ch in $script:propertiesEl.ChildNodes) {
		if ($ch.NodeType -eq 'Element' -and $ch.LocalName -eq 'CodeType') { return $ch.InnerText.Trim() }
	}
	return 'String'
}

# Элемент DSL: строка "(Код) Имя [Наименование]" ЛИБО объект {name,code,description,isFolder,childItems}.
function Resolve-PredefItem($val) {
	if ($val -is [string]) {
		$s = "$val"; $descRaw = $null; $hasDesc = $false
		if ($s -match '\[(.*)\]') { $descRaw = $Matches[1]; $hasDesc = $true; $s = $s -replace '\s*\[.*\]', '' }
		$m = [regex]::Match($s.Trim(), '^\s*(?:\(([^)]*)\)\s*)?(\S+)\s*$')
		$name = $m.Groups[2].Value
		$code = if ($m.Groups[1].Success) { $m.Groups[1].Value } else { '' }
		$desc = if ($hasDesc) { $descRaw } else { Split-CamelCase $name }
		return @{ name = $name; code = $code; desc = $desc; isFolder = $false; children = @() }
	}
	$gv = { param($o, [string[]]$keys) foreach ($k in $keys) { if ($o.PSObject.Properties[$k]) { return $o.$k } } return $null }
	$name = "$(& $gv $val @('name','имя'))"
	$codeV = & $gv $val @('code','код'); $code = if ($null -ne $codeV) { "$codeV" } else { '' }
	$hasDesc = $val.PSObject.Properties['description'] -or $val.PSObject.Properties['наименование']
	$descV = & $gv $val @('description','наименование')
	$desc = if ($hasDesc) { "$descV" } else { Split-CamelCase $name }
	$isFolder = (ConvertTo-DslBool (& $gv $val @('isFolder','группа')) 'isFolder' $false)
	$subs = & $gv $val @('childItems','подчиненные')
	return @{ name = $name; code = $code; desc = $desc; isFolder = $isFolder; children = @(if ($subs) { @($subs) } else { @() }) }
}

function Build-PredefItemXml([string]$indent, $val, [string]$codeType, [bool]$isExtension) {
	$r = Resolve-PredefItem $val
	$sb = New-Object System.Text.StringBuilder
	[void]$sb.Append("$indent<Item id=`"$(New-Guid-String)`">`r`n")
	[void]$sb.Append("$indent`t<Name>$(Esc-XmlText $r.name)</Name>`r`n")
	if (-not $r.code) { [void]$sb.Append("$indent`t<Code/>`r`n") }
	elseif ($codeType -eq 'Number') { [void]$sb.Append("$indent`t<Code xsi:type=`"xs:decimal`">$(Esc-XmlText $r.code)</Code>`r`n") }
	else { [void]$sb.Append("$indent`t<Code>$(Esc-XmlText $r.code)</Code>`r`n") }
	if ($r.desc -eq '') { [void]$sb.Append("$indent`t<Description/>`r`n") }
	else { [void]$sb.Append("$indent`t<Description>$(Esc-XmlText $r.desc)</Description>`r`n") }
	[void]$sb.Append("$indent`t<IsFolder>$(if ($r.isFolder) { 'true' } else { 'false' })</IsFolder>`r`n")
	if ($isExtension) { [void]$sb.Append("$indent`t<ExtensionState>Native</ExtensionState>`r`n") }
	if ($r.children.Count -gt 0) {
		[void]$sb.Append("$indent`t<ChildItems>`r`n")
		foreach ($c in $r.children) { [void]$sb.Append((Build-PredefItemXml "$indent`t`t" $c $codeType $isExtension)) }
		[void]$sb.Append("$indent`t</ChildItems>`r`n")
	}
	[void]$sb.Append("$indent</Item>`r`n")
	return $sb.ToString()
}

function Add-PredefinedItems($items) {
	$xsiType = $script:predefXsiTypeByObj[$script:objType]
	if (-not $xsiType) { Write-Error "add-predefined: тип объекта '$($script:objType)' не поддержан (только Catalog, ChartOfCharacteristicTypes)"; exit 1 }
	$isExtension = Test-ObjectAdopted
	if ($isExtension) {
		if ($script:formatRank -lt 219) {
			Write-Error "add-predefined: adopted object with own predefined items requires format 2.19+ (file is $($script:formatVersion))"
			exit 1
		}
		Ensure-PredefinedPropertyState
	}
	$codeType = Get-ObjectCodeType
	$version = $script:xmlDoc.DocumentElement.GetAttribute("version")
	$path = Get-PredefinedPath
	$itemsXml = ""
	foreach ($it in @($items)) { $itemsXml += (Build-PredefItemXml "`t" $it $codeType $isExtension) }
	$utf8Bom = New-Object System.Text.UTF8Encoding($true)
	if (Test-PendingOrFile $path) {
		$text = if ($script:pendingWrites.Contains($path)) { $script:pendingWrites[$path] } else { [System.IO.File]::ReadAllText($path, $utf8Bom) }
		$text = $text.Replace("</PredefinedData>", "$itemsXml</PredefinedData>")
	} else {
		$hdr = "<?xml version=`"1.0`" encoding=`"UTF-8`"?>`r`n<PredefinedData xmlns=`"http://v8.1c.ru/8.3/xcf/predef`" xmlns:v8=`"http://v8.1c.ru/8.1/data/core`" xmlns:xr=`"http://v8.1c.ru/8.3/xcf/readable`" xmlns:xs=`"http://www.w3.org/2001/XMLSchema`" xmlns:xsi=`"http://www.w3.org/2001/XMLSchema-instance`" xsi:type=`"$xsiType`" version=`"$version`">`r`n"
		$text = "$hdr$itemsXml</PredefinedData>`r`n"
	}
	# Создаваемый файл — по канону: без перевода строки в конце.
	$script:pendingWrites[$path] = $text.TrimEnd("`r", "`n")
	$n = @($items).Count
	Info "Added $n predefined item(s) → $path"
	$script:addCount += $n
}

# --- Inline mode conversion ---
if ($Operation) {
	$def = Convert-InlineToDefinition $Operation $Value
}
if (-not $def) {
	Write-Error "No definition loaded"
	exit 1
}

# --- Process complex property operations ---
if ($def.PSObject.Properties.Match("_complex").Count -gt 0 -and $def._complex) {
	foreach ($cop in $def._complex) {
		switch ($cop.action) {
			"add"    { Add-ComplexPropertyItem $cop.property $cop.values }
			"remove" { Remove-ComplexPropertyItem $cop.property $cop.values }
			"set"    { Set-ComplexProperty $cop.property $cop.values }
		}
	}
}

# --- Process standard operations ---
$def.PSObject.Properties | ForEach-Object {
	$prop = $_
	if ($prop.Name -eq "_complex") { return }
	$opKey = Resolve-OperationKey $prop.Name
	if (-not $opKey) {
		Die "Unknown operation: $($prop.Name)"
	}

	switch ($opKey) {
		"add"    { Process-Add $prop.Value }
		"remove" { Process-Remove $prop.Value }
		"modify" { Process-Modify $prop.Value }
	}
}

# ============================================================
# Section 14: Save + validate
# ============================================================

# Save XML
$settings = New-Object System.Xml.XmlWriterSettings
$settings.Encoding = New-Object System.Text.UTF8Encoding($true)  # with BOM
$settings.Indent = $false  # preserve original whitespace
$settings.NewLineHandling = [System.Xml.NewLineHandling]::None

# Write using XmlWriter to get proper encoding declaration
$memStream = New-Object System.IO.MemoryStream
$writer = [System.Xml.XmlWriter]::Create($memStream, $settings)
$script:xmlDoc.Save($writer)
$writer.Flush()
$writer.Close()

$bytes = $memStream.ToArray()
$memStream.Close()

# Fix encoding case: utf-8 → UTF-8 (cosmetic, 1C accepts both)
$text = [System.Text.Encoding]::UTF8.GetString($bytes)
# Remove BOM from string if present (we'll add it as bytes)
if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) {
	$text = $text.Substring(1)
}
$text = $text.Replace('encoding="utf-8"', 'encoding="UTF-8"')
# Пустой элемент: XmlWriter отдаёт `<a />`, Конфигуратор пишет `<a/>`. Внутри
# CDATA/комментария ` />` может быть содержимым (там `>` не экранируется),
# поэтому они идут первыми ветками альтернации и возвращаются как есть.
$text = [regex]::Replace($text, '(?s)<!\[CDATA\[.*?\]\]>|<!--.*?-->|(?<=\S) />', { param($m) if ($m.Value -eq ' />') { '/>' } else { $m.Value } })

# Write with BOM
$utf8Bom = New-Object System.Text.UTF8Encoding($true)
# Целевой перевод строки: стиль файла-назначения — правка наследует его (#44/#46/#47),
# новый файл получает канон выгрузки CRLF. Зеркало _detect_xml_style в py-порту.
$targetEol = if ((Test-Path -LiteralPath $resolvedPath) -and ([System.IO.File]::ReadAllText($resolvedPath) -notmatch "`r`n")) { "`n" } else { "`r`n" }
$text = ($text -replace "`r`n", "`n") -replace "`n", $targetEol
[System.IO.File]::WriteAllText($resolvedPath, $text, $utf8Bom)

Info "Saved: $resolvedPath"

foreach ($pw in $script:pendingWrites.GetEnumerator()) {
	$pwDir = Split-Path $pw.Key
	if (-not (Test-Path $pwDir)) { New-Item -ItemType Directory -Path $pwDir -Force | Out-Null }
	[System.IO.File]::WriteAllText($pw.Key, $pw.Value, $utf8Bom)
}

# ============================================================
# Section 15: Auto-validate
# ============================================================

if (-not $NoValidate) {
	# Внешняя обработка/отчёт — автономный объект, meta-validate его не знает (#108).
	$validateSkill = if (@('ExternalDataProcessor','ExternalReport') -contains $script:objType) { "epf-validate" } else { "meta-validate" }
	$validateScript = Join-Path (Join-Path $PSScriptRoot "..\..\$validateSkill") "scripts\$validateSkill.ps1"
	$validateScript = [System.IO.Path]::GetFullPath($validateScript)
	if (Test-Path $validateScript) {
		Write-Host ""
		Write-Host "--- Running $validateSkill ---" -ForegroundColor DarkGray
		& powershell.exe -NoProfile -File $validateScript -ObjectPath $resolvedPath
	} else {
		Write-Host ""
		Write-Host "[SKIP] $validateSkill not found at: $validateScript" -ForegroundColor DarkGray
	}
}

# ============================================================
# Section 16: Summary
# ============================================================

Write-Host ""
Write-Host "=== meta-edit summary ===" -ForegroundColor Green
Write-Host "  Object:   $($script:objType).$($script:objName)"
Write-Host "  Added:    $($script:addCount)"
Write-Host "  Removed:  $($script:removeCount)"
Write-Host "  Modified: $($script:modifyCount)"
if ($script:warnCount -gt 0) {
	Write-Host "  Warnings: $($script:warnCount)" -ForegroundColor Yellow
}

$totalChanges = $script:addCount + $script:removeCount + $script:modifyCount
if ($totalChanges -eq 0) {
	Write-Host "  No changes applied." -ForegroundColor Yellow
}

exit 0
