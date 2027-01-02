# template-remove v1.10 — Remove template from 1C object
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
param(
	[Parameter(Mandatory)]
	[Alias("ProcessorName")]
	[string]$ObjectName,

	[Parameter(Mandatory)]
	[string]$TemplateName,

	[string]$SrcDir = "src",

	[switch]$Force
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding = [System.Text.Encoding]::UTF8

# --- Проверки ---

$rootXmlPath = Join-Path $SrcDir "$ObjectName.xml"
if (-not (Test-Path $rootXmlPath)) {
	Write-Error "Root object XML not found: $rootXmlPath"
	exit 1
}

$processorDir = Join-Path $SrcDir $ObjectName
$templatesDir = Join-Path $processorDir "Templates"
$templateMetaPath = Join-Path $templatesDir "$TemplateName.xml"
$templateDir = Join-Path $templatesDir $TemplateName

if (-not (Test-Path $templateMetaPath)) {
	Write-Error "Template metadata not found: $templateMetaPath"
	exit 1
}

# Каноническое имя макета из метаданных (регистр аргумента может отличаться).
$templateNameActual = $TemplateName
try {
	$templateMetaDoc = New-Object System.Xml.XmlDocument
	$templateMetaDoc.PreserveWhitespace = $true
	$templateMetaDoc.Load((Resolve-Path -LiteralPath $templateMetaPath).ProviderPath)
	$templateMetaNameNode = $templateMetaDoc.SelectSingleNode("/*[local-name()='MetaDataObject']/*[local-name()='Template']/*[local-name()='Properties']/*[local-name()='Name']")
	if ($templateMetaNameNode -and $templateMetaNameNode.InnerText.Trim()) { $templateNameActual = $templateMetaNameNode.InnerText.Trim() }
} catch { }

# --- Загрузка корневого XML: вид и имя объекта ---

$rootXmlFull = Resolve-Path $rootXmlPath
$xmlDoc = New-Object System.Xml.XmlDocument
$xmlDoc.PreserveWhitespace = $true
$xmlDoc.Load($rootXmlFull.ProviderPath)

$nsMgr = New-Object System.Xml.XmlNamespaceManager($xmlDoc.NameTable)
$nsMgr.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")

$typeNode = $null
foreach ($c in $xmlDoc.DocumentElement.ChildNodes) {
	if ($c.NodeType -eq [System.Xml.XmlNodeType]::Element) { $typeNode = $c; break }
}
if (-not $typeNode) {
	Write-Error "Cannot determine object kind in $rootXmlPath"
	exit 1
}
$mdType = $typeNode.LocalName
$nameNode = $typeNode.SelectSingleNode("md:Properties/md:Name", $nsMgr)
$objMetaName = if ($nameNode -and $nameNode.InnerText.Trim()) { $nameNode.InnerText.Trim() } else { [System.IO.Path]::GetFileNameWithoutExtension($rootXmlPath) }
$templateRef = "$mdType.$objMetaName.Template.$templateNameActual"

# --- Поиск внешних ссылок на макет ---

function Get-LongPath {
	param([string]$path)
	if (-not (Test-Path -LiteralPath $path)) { return "" }
	return (Get-Item -LiteralPath $path -Force).FullName
}

$configDir = $null
$probe = Get-LongPath $SrcDir
for ($depth = 0; $depth -lt 4; $depth++) {
	if (-not $probe) { break }
	if (Test-Path (Join-Path $probe "Configuration.xml")) { $configDir = $probe; break }
	$probe = Split-Path $probe
}

$rootXmlLong = Get-LongPath $rootXmlFull.ProviderPath
$templateMetaFull = Get-LongPath $templateMetaPath
$templateDirFull = Get-LongPath $templateDir

$references = @()
if ($configDir) {
	$refPattern = '<([A-Za-z0-9_.]+)>' + [regex]::Escape($templateRef) + '</'
	$scanSw = [System.Diagnostics.Stopwatch]::StartNew()
	$scanned = 0
	foreach ($fp in [System.IO.Directory]::EnumerateFiles($configDir, "*.xml", [System.IO.SearchOption]::AllDirectories)) {
		if ($fp -eq $rootXmlLong) { continue }                          # свой файл чистится всегда
		if ($fp -eq $templateMetaFull) { continue }                     # файлы удаляемого макета
		if ($templateDirFull -and ($fp -eq $templateDirFull -or $fp.StartsWith($templateDirFull + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase))) { continue }
		$rel = $fp.Substring($configDir.Length + 1)
		if ($rel -eq "ConfigDumpInfo.xml") { continue }
		$scanned++
		$content = [System.IO.File]::ReadAllText($fp, [System.Text.Encoding]::UTF8)
		if (-not $content.Contains($templateRef)) { continue }
		foreach ($m in [regex]::Matches($content, $refPattern)) {
			$references += @{ Path = $fp; Rel = $rel; Tag = $m.Groups[1].Value }
		}
	}
	$scanSw.Stop()
	if ($scanSw.Elapsed.TotalSeconds -ge 5) {
		Write-Host "[INFO] Scanned $scanned files for references in $([math]::Round($scanSw.Elapsed.TotalSeconds, 1))s"
	}
}

# --- План удаления (печатается до любых изменений) ---

Write-Host ""
Write-Host "--- Plan ---"
if (Test-Path -LiteralPath $templateDir) {
	$filesInTemplate = @(Get-ChildItem -LiteralPath $templateDir -Recurse -File | Sort-Object FullName)
	Write-Host "Delete directory: $templateDir ($($filesInTemplate.Count) file(s))"
	foreach ($file in $filesInTemplate) {
		Write-Host "  $($file.FullName)"
	}
} else {
	Write-Host "Delete directory: (not present) $templateDir"
}
Write-Host "Delete file: $templateMetaPath"
Write-Host "Modify root XML: $rootXmlPath"
$hasChildRegistration = $false
foreach ($node in $xmlDoc.SelectNodes("//md:ChildObjects/md:Template", $nsMgr)) {
	if ($node.InnerText -eq $templateNameActual) { $hasChildRegistration = $true; break }
}
if ($hasChildRegistration) {
	Write-Host "  - remove <Template>$templateNameActual</Template> from ChildObjects"
}
$mainDCS = $xmlDoc.SelectSingleNode("//md:MainDataCompositionSchema", $nsMgr)
if ($mainDCS -and $mainDCS.InnerText -match "Template\.$([regex]::Escape($templateNameActual))$") {
	Write-Host "  - clear <MainDataCompositionSchema>$($mainDCS.InnerText)</MainDataCompositionSchema>"
}

# --- Проверка ссылок и гейт ---

Write-Host ""
Write-Host "--- References ---"
if ($references.Count -gt 0) {
	Write-Host "[WARN]  Found $($references.Count) reference(s) to ${templateRef}:"
	foreach ($grp in ($references | Group-Object { "$($_.Rel)|$($_.Tag)" } | Sort-Object Name)) {
		$parts = $grp.Name.Split("|")
		$suffix = if ($grp.Count -gt 1) { " x$($grp.Count)" } else { "" }
		Write-Host "  [unresolved] $($parts[0]) — <$($parts[1])>$suffix"
	}
	Write-Host ""
	if (-not $Force) {
		Write-Host "[BLOCKED] Removal stopped: $($references.Count) reference(s) found. No changes made."
		Write-Host "-Force would remove the template but would NOT fix the listed reference(s);"
		Write-Host "they would remain broken."
		Write-Host "Rerun with -Force only after the user confirms this plan,"
		Write-Host "or if the user already approved it in this task."
		exit 1
	}
	Write-Host "[WARN]  -Force: external reference(s) will NOT be modified and will remain broken"
} elseif (-not $configDir) {
	Write-Host "[WARN]  Configuration root not found — references in other objects were not checked"
} else {
	Write-Host "[OK]    No references found"
}
if ($configDir) {
	Write-Host "[INFO]  XML references only; BSL calls (e.g. ПолучитьМакет) are not scanned"
}
Write-Host ""

# --- Удаление файлов ---

if (Test-Path $templateDir) {
	Remove-Item -Path $templateDir -Recurse -Force
	Write-Host "[OK] Deleted directory: $templateDir"
}

Remove-Item -Path $templateMetaPath -Force
Write-Host "[OK] Deleted file: $templateMetaPath"

# --- Модификация корневого XML ---

# Удалить <Template>TemplateName</Template> из ChildObjects
$templateNodes = $xmlDoc.SelectNodes("//md:ChildObjects/md:Template", $nsMgr)
foreach ($node in $templateNodes) {
	if ($node.InnerText -eq $templateNameActual) {
		$parent = $node.ParentNode
		# Удалить предшествующий whitespace
		$prev = $node.PreviousSibling
		if ($prev -and $prev.NodeType -eq [System.Xml.XmlNodeType]::Whitespace) {
			$parent.RemoveChild($prev) | Out-Null
		}
		$parent.RemoveChild($node) | Out-Null
		# Опустевший контейнер: остаётся отступ-whitespace, и XmlWriter пишет пару
		# <ChildObjects>\n\t\t</ChildObjects>. Платформа пишет только <ChildObjects/>
		# (1394 самозакрывающихся на acc+erp, пустых пар ни в одной форме — 0).
		if ($parent.SelectNodes("*").Count -eq 0) { $parent.IsEmpty = $true }
		break
	}
}

# Очистить MainDataCompositionSchema если указывала на этот макет
if ($mainDCS -and $mainDCS.InnerText -match "Template\.$([regex]::Escape($templateNameActual))$") {
	$mainDCS.InnerText = ""
	Write-Host "[OK] Cleared <MainDataCompositionSchema>"
}

# Сохранить с BOM
$encBom = New-Object System.Text.UTF8Encoding($true)
$settings = New-Object System.Xml.XmlWriterSettings
$settings.Encoding = $encBom
$settings.Indent = $false
$settings.NewLineHandling = [System.Xml.NewLineHandling]::None

# Через MemoryStream, а не прямо в файл: нужен шаг пост-обработки строки.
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
$targetEol = if ((Test-Path -LiteralPath $rootXmlFull.ProviderPath) -and ([System.IO.File]::ReadAllText($rootXmlFull.ProviderPath) -notmatch "`r`n")) { "`n" } else { "`r`n" }
$xmlText = ($xmlText -replace "`r`n", "`n") -replace "`n", $targetEol
[System.IO.File]::WriteAllText($rootXmlFull.ProviderPath, $xmlText, $encBom)

Write-Host "[OK] Template $templateNameActual removed from $rootXmlPath"
