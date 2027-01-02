# cfe-borrow v1.70 — Borrow objects from configuration into extension (CFE)
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
[CmdletBinding(PositionalBinding=$false)]
param(
	[Parameter(Mandatory)][string]$ExtensionPath,
	[Parameter(Mandatory)][string]$ConfigPath,
	[string]$Object,
	[string]$BorrowMainAttribute,
	[string]$Module,
	[switch]$Check,
	[switch]$Actualize
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Info([string]$msg) { Write-Host "[INFO] $msg" }
function Warn([string]$msg) { Write-Host "[WARN] $msg" }

# Form data-binding tags (value = attribute path). A binding survives only if its root
# attribute is borrowed into the form's <Attributes>; otherwise it must be stripped or the
# platform rejects the form with "Неверный путь к данным" on load.
# RowPictureDataPath тоже путь к данным («Объект.Товары.РасхождениеЗаказ», «Список.DefaultPicture»),
# а не индекс картинки: эталон Конфигуратора сохраняет его с заимствованным основным реквизитом
# и выбрасывает без него — то же правило, что у остальных путей.
$script:formBindingDataTags = @('DataPath','TitleDataPath','FooterDataPath','HeaderDataPath','MultipleValueDataPath','MultipleValuePresentDataPath','RowPictureDataPath')
# Picture-path binding tags (value = picture index path, never a data attribute) — always stripped in the skeleton.
$script:formBindingPictureTags = @('MultipleValuePictureDataPath')

# Пути ссылок параметров выбора, которые пришлось вырезать (для предупреждения в конце)
$script:droppedLinks = @()

# id основного реквизита в заимствованной форме — как у Конфигуратора
$script:mainAttrId = "1000001"

# Виды дочерних объектов, которые заимствуются в оболочку поимённо (табличные части — отдельно)
$script:childObjectKinds = @('Attribute','Dimension','Resource','AddressingAttribute','AccountingFlag','ExtDimensionAccountingFlag')

# Виды подобъектов в -Object (Тип.Имя.<Вид>.<Имя>). Признак учёта субконто идёт только вместе с
# ТЧ видов субконто (свойства ExtDimensionTypes у оболочки) — по одному не заимствуется.
$script:subObjectKinds = @('Attribute','TabularSection','Dimension','Resource','AddressingAttribute','AccountingFlag')
# Своя колонка в заимствованной ТЧ: у этих видов — отказ UpdateDBCfg на любой платформе, у БП и
# Задачи — ниже 8.3.25 (граница по версии платформы, не по режиму)
$script:tsOwnColumnsBlocked = @('ChartOfCharacteristicTypes','ChartOfAccounts','ChartOfCalculationTypes')
$script:tsOwnColumnsFromPlatform = @{ 'BusinessProcess' = '8.3.25'; 'Task' = '8.3.25' }

# Прямые дети <Form>, которые в заимствованную форму не переносятся.
# Структурные секции: AutoCommandBar и ChildItems забираются отдельно, остальные выбрасываются целиком.
$script:formStructuralSections = @('Events','Attributes','Commands','Parameters','CommandInterface')
# Свойства формы, значение которых — имя реквизита формы (реквизиты не заимствуются, ссылка повиснет).
$script:formAttributeRefProps = @('ReportResult','DetailsData','VariantAppearance','GroupList')

# Strip data-binding tags whose root attribute isn't borrowed.
# $mainAttrName задан (BorrowMainAttribute): оставить привязки от его имени, остальные снять.
# Пусто (скелет без основного реквизита): снять все. Картиночные пути снимаются всегда.
function Strip-FormBindings {
	param([string]$xml, [string]$mainAttrName)
	foreach ($tag in $script:formBindingDataTags) {
		if ($mainAttrName) {
			# Оставить и «Список.Поле», и путь ровно на сам реквизит («Список» у таблицы формы)
			$root = [regex]::Escape($mainAttrName)
			$xml = [regex]::Replace($xml, "\s*<$tag>(?!$root(\.|<))[^<]*</$tag>", '')
		} else {
			$xml = [regex]::Replace($xml, "\s*<$tag>[^<]*</$tag>", '')
		}
	}
	foreach ($tag in $script:formBindingPictureTags) {
		$xml = [regex]::Replace($xml, "\s*<$tag>[^<]*</$tag>", '')
	}
	return $xml
}

# Сдвиг блока на уровень вглубь для <BaseForm>; $firstIndent — отступ первой строки.
# Таб добавляется только в пробельные промежутки между тегами: строки продолжения многострочного
# текста (<v8:content>, текст запроса) — часть значения. Со сдвигом снимок расходился с формой,
# и Конфигуратор показывал такой текст изменённым в расширении. Пробельный промежуток между
# открывающим и закрывающим тегом одного элемента — тоже значение, его не сдвигаем.
function Get-BaseFormIndented {
	param([string]$xml, [string]$firstIndent)
	$parts = [regex]::Split($xml, '(<(?:[^>"'']|"[^"]*"|''[^'']*'')*>)')
	for ($i = 0; $i -lt $parts.Count; $i += 2) {
		$seg = $parts[$i]
		if (-not $seg.Contains("`n") -or $seg.Trim()) { continue }
		$prevTag = if ($i -gt 0) { $parts[$i - 1] } else { '' }
		$nextTag = if ($i + 1 -lt $parts.Count) { $parts[$i + 1] } else { '' }
		$m = [regex]::Match($prevTag, '^<([\w:.-]+)[^>]*(?<!/)>$')
		if ($m.Success -and $nextTag -ceq "</$($m.Groups[1].Value)>") { continue }
		$parts[$i] = $seg.Replace("`n", "`n`t")
	}
	return $firstIndent + ($parts -join '')
}

# Связи формы — параметров выбора (<ChoiceParameterLinks>/<xr:Link>) и по типу (<TypeLink>) —
# хранят путь в <xr:DataPath>, обычным стриппингом он не снимается. Путь — внутренняя ссылка
# платформы: в выгрузке она пишет имя, а если имя в контексте формы не разрешается — код.
# Текстовое имя в расширении разрешается, только если его корень объявлен в <Attributes> самой
# заимствованной формы; иначе платформа отвергает загрузку — «Неверный путь к полю - X».
# Конфигуратор поэтому пишет текст там, где он разрешается, и код — где нет.
# Грамматика кода (оракул «код в форму конфигурации → загрузка → выгрузка → имя», 8.3.27; эталоны
# Конфигуратора УТ, Issue66Example4-7 и расширения из рабочих проектов):
#   первый сегмент  <id>                — реквизит ИСХОДНОЙ формы (в расширении реквизиты
#                                         перенумерованы в 1000000+, ссылка остаётся в нумерации базы);
#                   <id>:<CurrentData>  — элемент-таблица исходной формы, её текущая строка;
#   дальше          0:<uuid>            — реквизит/ТЧ/измерение/ресурс метаданных источника;
#                   <id>                — колонка реквизита формы;
#                   <id>:<AddColumn>    — колонка AdditionalColumns;
#                   -<k>                — стандартный реквизит, код по виду объекта ($script:stdFieldCodes).
# В расширении платформа код обратно в имя не переводит, а висячий код грузит молча — ошибка
# кодирования не упадёт, а тихо не сработает. Поэтому кодируется только измеренное; прочее
# вырезается с предупреждением: связь — удобство подбора, без неё форма работает, с неверной
# текстовой — не грузится вовсе.
$script:linkCurrentData = '02023637-7868-4a5f-8576-835a76e0c9ba'
$script:linkAddColumn = '5bdad865-f2c5-434b-8041-ba4aad3b6687'
# Коды стандартных реквизитов — свой порядок у каждого вида (оракул 8.3.27; в XML объекта
# полного списка нет). Незамеренное (-1, скрытые поля, колонки ExtDimensionTypes) — не кодируем.
$script:stdFieldCodes = @{
	'Catalog' = @{ Code=-2; Description=-3; Parent=-4; Owner=-5; IsFolder=-6; DeletionMark=-7; Ref=-8; DataVersion=-9; Predefined=-10; PredefinedDataName=-13 }
	'Document' = @{ Number=-2; Date=-3; DeletionMark=-4; Ref=-5; DataVersion=-6; Posted=-7; RegisterRecords=-8 }
	'ChartOfCharacteristicTypes' = @{ Ref=-2; DataVersion=-3; DeletionMark=-4; Predefined=-5; Parent=-6; IsFolder=-7; Code=-8; Description=-9; ValueType=-11; PredefinedDataName=-14 }
	'ChartOfAccounts' = @{ Ref=-2; DataVersion=-3; DeletionMark=-4; Predefined=-5; Parent=-6; Code=-7; Description=-8; Type=-10; OffBalance=-11; ExtDimensionTypes=-12; Order=-17; PredefinedDataName=-28 }
	'ChartOfCalculationTypes' = @{ Code=-2; Description=-3; ActionPeriodIsBasic=-4; DeletionMark=-5; Ref=-6; DataVersion=-7; Predefined=-8; PredefinedDataName=-11; DisplacingCalculationTypes=-20; LeadingCalculationTypes=-30 }
	'ExchangePlan' = @{ Code=-2; Description=-3; DeletionMark=-4; Ref=-6; DataVersion=-7; SentNo=-9; ReceivedNo=-10; ThisNode=-13; ExchangeDate=-14 }
	'BusinessProcess' = @{ Number=-2; Date=-3; DeletionMark=-4; Ref=-5; DataVersion=-6; Completed=-7; HeadTask=-8; Started=-9 }
	'Task' = @{ Number=-2; Date=-3; DeletionMark=-4; Ref=-5; DataVersion=-6; BusinessProcess=-7; RoutePoint=-8; Description=-9; Executed=-10 }
	'InformationRegisterRecord' = @{ Period=-2; Recorder=-3; LineNumber=-4; Active=-5 }
	'AccumulationRegisterRow' = @{ Period=-2; Recorder=-3; LineNumber=-4; Active=-5; RecordType=-9; SecondPeriod=-10; MinutePeriod=-11; HourPeriod=-12; DayPeriod=-13; WeekPeriod=-14; TenDaysPeriod=-15 }
	'TabularSectionRow' = @{ LineNumber=-2 }
}
# Тип основного реквизита → вид для таблицы стандартных кодов (запись РС — сам реквизит,
# набор записей РН — строка таблицы на нём)
$script:mainAttrKinds = @{
	'CatalogObject'='Catalog'; 'DocumentObject'='Document'; 'ChartOfCharacteristicTypesObject'='ChartOfCharacteristicTypes'
	'ChartOfAccountsObject'='ChartOfAccounts'; 'ChartOfCalculationTypesObject'='ChartOfCalculationTypes'
	'ExchangePlanObject'='ExchangePlan'; 'BusinessProcessObject'='BusinessProcess'; 'TaskObject'='Task'
	'InformationRegisterRecordManager'='InformationRegisterRecord'; 'AccumulationRegisterRecordSet'='AccumulationRegisterRow'
	'ConstantsSet'='ConstantsSet'
}

# Путь связи → текст (разрешается в расширении), код или $null (вырезать).
# $ctx: MainName, MainId, MainBorrowed, MainKind, BorrowedNames (реквизиты объекта в расширении;
# $null — все), AttrUuids (имя/«ТЧ.Реквизит» → uuid),
# FormAttrIds, FormAttrCols («Реквизит.Колонка» → id), AddCols («<путь таблицы>.Колонка» → id),
# Tables (имя элемента-таблицы → @{ Id; Path }).
function Resolve-LinkDataPath {
	param([string]$path, $ctx)

	# Уже код (форма-источник сама из расширения, или висячая ссылка в типовой) — как есть
	if ($path -match '^-?\d') { return $path }
	$main = $ctx.MainName

	# Текущая строка элемента-таблицы
	$cd = [regex]::Match($path, '^Items\.([^.]+)\.CurrentData\.([^.]+)$')
	if ($cd.Success) {
		$tbl = $ctx.Tables[$cd.Groups[1].Value]
		$field = $cd.Groups[2].Value
		if (-not $tbl) { return $null }
		$tp = $tbl.Path
		$prefix = "$($tbl.Id):$($script:linkCurrentData)"
		if ($main -and ($tp -ceq $main -or $tp.StartsWith("$main.", [StringComparison]::Ordinal))) {
			# Таблица на основном реквизите: с заимствованным — текст разрешается (эталоны 7_1, УТ)
			if ($ctx.MainBorrowed) { return $path }
			if ($tp -ceq $main) {
				# Строки самого основного реквизита — набор записей регистра накопления
				if ($ctx.MainKind -ne 'AccumulationRegisterRow') { return $null }
				if ($ctx.AttrUuids.ContainsKey($field)) { return "$prefix/0:$($ctx.AttrUuids[$field])" }
				$code = $script:stdFieldCodes['AccumulationRegisterRow'][$field]
				if ($code) { return "$prefix/$code" }
				return $null
			}
			$ts = $tp.Substring($main.Length + 1)
			if ($ts.Contains('.')) { return $null }
			if ($ctx.AttrUuids.ContainsKey("$ts.$field")) { return "$prefix/0:$($ctx.AttrUuids["$ts.$field"])" }
			if ($ctx.AddCols.ContainsKey("$tp.$field")) { return "$prefix/$($ctx.AddCols["$tp.$field"]):$($script:linkAddColumn)" }
			$code = $script:stdFieldCodes['TabularSectionRow'][$field]
			if ($code) { return "$prefix/$code" }
			return $null
		}
		# Таблица на реквизите формы: реквизиты формы не заимствуются никогда — только код
		# (текст платформа отвергает и с заимствованным основным реквизитом, оракул 8.3.27)
		if ($ctx.FormAttrIds.ContainsKey($tp) -and $ctx.FormAttrCols.ContainsKey("$tp.$field")) {
			return "$prefix/$($ctx.FormAttrCols["$tp.$field"])"
		}
		return $null
	}

	# Путь от основного реквизита формы
	if ($main -and $path.StartsWith("$main.", [StringComparison]::Ordinal)) {
		$rest = $path.Substring($main.Length + 1)
		if ($ctx.MainBorrowed) {
			# Заимствованный реквизит объекта разрешается текстом и остаётся читаемым. Стандартное
			# поле («Объект.Owner», «Объект.Date») и реквизит, который в расширение не попал (в режиме
			# Form заимствуется только используемое формой) — нет: платформа отвергает «Неверный путь
			# к полю». Конфигуратор в обоих случаях ставит ссылку на сам основной реквизит (эталоны
			# Issue66Example7_1 и УТ Претензии.ФормаЭлементаСамообслуживание).
			$borrowed = $null -eq $ctx.BorrowedNames -or $ctx.BorrowedNames.ContainsKey($rest.Split('.')[0])
			if ($borrowed -and $ctx.AttrUuids.ContainsKey($rest)) { return $path }
			return $ctx.MainId
		}
		# Код пути на константу набора не измерен — такую связь вырезаем, а не кодируем наугад
		if ($ctx.MainKind -eq 'ConstantsSet') { return $null }
		$segs = $rest.Split('.')
		if ($segs.Count -eq 1) {
			if ($ctx.AttrUuids.ContainsKey($rest)) { return "$($ctx.MainId)/0:$($ctx.AttrUuids[$rest])" }
			$codes = if ($ctx.MainKind) { $script:stdFieldCodes[$ctx.MainKind] } else { $null }
			if ($codes -and $codes.ContainsKey($rest)) { return "$($ctx.MainId)/$($codes[$rest])" }
			return $null
		}
		if ($segs.Count -eq 2 -and $ctx.AttrUuids.ContainsKey($segs[0]) -and $ctx.AttrUuids.ContainsKey($rest)) {
			return "$($ctx.MainId)/0:$($ctx.AttrUuids[$segs[0]])/0:$($ctx.AttrUuids[$rest])"
		}
		return $null
	}

	# Путь от реквизита формы — только по id исходной формы, в обоих режимах
	$segs = $path.Split('.')
	if ($ctx.FormAttrIds.ContainsKey($segs[0])) {
		$attrId = $ctx.FormAttrIds[$segs[0]]
		if ($segs.Count -eq 1) { return $attrId }
		if ($segs.Count -eq 2 -and $ctx.FormAttrCols.ContainsKey($path)) { return "$attrId/$($ctx.FormAttrCols[$path])" }
		return $null
	}

	# Прочее: с заимствованным основным реквизитом текст может разрешиться, без него — нет
	if ($ctx.MainBorrowed) { return $path }
	return $null
}

# Путь в <xr:DataPath> блока связи → разрешённый; неразрешимый блок вырезается целиком
function Rewrite-LinkBlocks {
	param([string]$xml, [string]$blockPattern, $ctx)

	return [regex]::Replace($xml, $blockPattern, {
		param($m)
		$link = $m.Value
		$dp = [regex]::Match($link, '<xr:DataPath[^>]*>([^<]+)</xr:DataPath>')
		if (-not $dp.Success) { return $link }
		$path = $dp.Groups[1].Value
		$resolved = Resolve-LinkDataPath $path $ctx
		if ($null -eq $resolved) {
			$script:droppedLinks += $path
			return ''
		}
		if ($resolved -ceq $path) { return $link }
		return $link.Substring(0, $dp.Groups[1].Index) + $resolved + $link.Substring($dp.Groups[1].Index + $dp.Groups[1].Length)
	})
}

function Rewrite-ChoiceParameterLinks {
	param([string]$xml, $ctx)

	if ($xml -notmatch '<ChoiceParameterLinks>') { return $xml }
	$xml = Rewrite-LinkBlocks $xml '(?s)\s*<xr:Link>.*?</xr:Link>' $ctx
	# Опустевший контейнер платформе не нужен
	$xml = [regex]::Replace($xml, '(?s)\s*<ChoiceParameterLinks>\s*</ChoiceParameterLinks>', '')
	return $xml
}

# Связь по типу — тот же путь и то же правило (эталоны УТ ВводОстатков.ФормаРасчетыМеждуОрганизациями:
# без основного реквизита — код, с ним — текст)
function Rewrite-TypeLinks {
	param([string]$xml, $ctx)

	if ($xml -notmatch '<TypeLink>') { return $xml }
	return Rewrite-LinkBlocks $xml '(?s)\s*<TypeLink>.*?</TypeLink>' $ctx
}

# Имена ПРЯМЫХ детей собственного <ChildObjects> объекта — для дедупа при повторном
# заимствовании. Текстом это не снять: regex «первый <ChildObjects> до первого </ChildObjects>»
# у объекта с табличными частями обрывается на закрытии первой ТЧ, забирает имена её колонок и
# теряет то, что идёт после неё.
function Get-OwnChildObjectNames {
	param([string]$objFile)

	$names = @{}
	if (-not (Test-Path -LiteralPath $objFile)) { return $names }
	$doc = New-Object System.Xml.XmlDocument
	$doc.PreserveWhitespace = $false
	try { $doc.Load($objFile) } catch { return $names }
	$objEl = $null
	foreach ($c in $doc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $objEl = $c; break }
	}
	if (-not $objEl) { return $names }
	$childObjs = $objEl.SelectSingleNode("*[local-name()='ChildObjects']")
	if (-not $childObjs) { return $names }
	foreach ($child in $childObjs.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		$nameNode = $child.SelectSingleNode("*[local-name()='Properties']/*[local-name()='Name']")
		if ($nameNode) { $names[$nameNode.InnerText.Trim()] = $true }
	}
	return $names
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

# Вставка ОДНОГО узла <tag> ($fragment — с отступом прямого ребёнка) в СОБСТВЕННЫЙ <ChildObjects>
# объекта на место по канону вида — как Find-ChildAnchor, только по тексту: за последним своим тегом,
# иначе перед первой группой, идущей по канону позже, иначе перед закрывающим тегом. Свой контейнер
# открывается первым (свойства объекта <ChildObjects> не содержат) и закрывается последним: вложенные
# <ChildObjects> табличных частей лежат внутри него, поиск «первого </ChildObjects>» уводил вставку в ТЧ.
# Прямые дети — по глубине вложенности, не по отступу. Строку с одним тегом дополняем целой строкой,
# перевод строки — из самого файла. $null — своего <ChildObjects> у объекта нет.
function Insert-IntoOwnChildObjectsByCanon {
	param([string]$text, [string]$fragment, [string]$tag, [string]$objType)

	$eol = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
	$frag = ($fragment.TrimEnd().TrimStart([char[]]"`r`n") -replace "`r`n", "`n") -replace "`n", $eol
	$mOpen = [regex]::Match($text, '<ChildObjects\b[^>]*?(/?)>')
	if (-not $mOpen.Success) { return $null }

	# Начало строки и отступ до позиции p; Indent = $null — перед p на строке есть что-то кроме пробелов
	$lineAt = {
		param([int]$p)
		$ls = if ($p -gt 0) { $text.LastIndexOf("`n", $p - 1) + 1 } else { 0 }
		$pre = $text.Substring($ls, $p - $ls)
		@{ Start = $ls; Indent = $(if ($pre.Trim().Length -eq 0) { $pre } else { $null }) }
	}

	if ($mOpen.Groups[1].Value) {
		# Контейнер самозакрытый — детей у него нет, раскрыть с единственным узлом
		$ind = (& $lineAt $mOpen.Index).Indent
		if ($null -eq $ind) { $ind = "" }
		return $text.Substring(0, $mOpen.Index) + "<ChildObjects>" + $eol + $frag + $eol + $ind + "</ChildObjects>" + $text.Substring($mOpen.Index + $mOpen.Length)
	}
	$closes = [regex]::Matches($text, '</ChildObjects\s*>')
	if ($closes.Count -eq 0) { return $null }
	$mClose = $closes[$closes.Count - 1]
	$bodyStart = $mOpen.Index + $mOpen.Length
	if ($mClose.Index -lt $bodyStart) { return $null }
	$starts = New-Object System.Collections.Generic.List[object]
	$depth = 0
	foreach ($m in [regex]::Matches($text.Substring($bodyStart, $mClose.Index - $bodyStart), '<(/?)([\w:.-]+)[^>]*?(/?)>')) {
		if ($m.Groups[1].Value) { $depth--; continue }
		if ($depth -eq 0) {
			$nm = $m.Groups[2].Value
			$starts.Add(@{ Pos = $bodyStart + $m.Index; Tag = $nm.Substring($nm.LastIndexOf(':') + 1) })
		}
		if (-not $m.Groups[3].Value) { $depth++ }
	}
	$pos = $mClose.Index
	$lastIdx = -1
	for ($i = 0; $i -lt $starts.Count; $i++) { if ($starts[$i].Tag -ceq $tag) { $lastIdx = $i } }
	$order = (Get-ObjectChildOrder)[$objType]
	if ($lastIdx -ge 0) {
		if ($lastIdx + 1 -lt $starts.Count) { $pos = $starts[$lastIdx + 1].Pos }
	} elseif ($order -and ($order -ccontains $tag)) {
		$later = @($order | Select-Object -Skip ([array]::IndexOf([string[]]$order, $tag) + 1))
		foreach ($s in $starts) { if ($later -ccontains $s.Tag) { $pos = $s.Pos; break } }
	}
	$line = & $lineAt $pos
	if ($null -ne $line.Indent) {
		return $text.Substring(0, $line.Start) + $frag + $eol + $text.Substring($line.Start)
	}
	return $text.Substring(0, $pos) + $frag.TrimStart() + $text.Substring($pos)
}

# Insert-IntoOwnChildObjectsByCanon, но своего <ChildObjects> нет — создать его последним ребёнком
# элемента объекта; вставить всё равно некуда — отказ, а не молчаливое «добавлено».
function Insert-OwnChildOrDie {
	param([string]$text, [string]$fragment, [string]$tag, [string]$objType, [string]$objFile)

	if (-not [regex]::IsMatch($text, '<ChildObjects\b')) {
		$ends = [regex]::Matches($text, '</' + [regex]::Escape($objType) + '\s*>')
		if ($ends.Count -gt 0) {
			$mEnd = $ends[$ends.Count - 1]
			$ls = if ($mEnd.Index -gt 0) { $text.LastIndexOf("`n", $mEnd.Index - 1) + 1 } else { 0 }
			$pre = $text.Substring($ls, $mEnd.Index - $ls)
			if ($pre.Trim().Length -eq 0) {
				$eol = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
				$text = $text.Substring(0, $ls) + $pre + "`t<ChildObjects/>" + $eol + $text.Substring($ls)
			} else {
				$text = $text.Substring(0, $mEnd.Index) + "<ChildObjects/>" + $text.Substring($mEnd.Index)
			}
		}
	}
	$result = Insert-IntoOwnChildObjectsByCanon $text $fragment $tag $objType
	if ($null -eq $result) {
		Write-Error "Cannot insert <${tag}>: no own <ChildObjects> in $objFile"
		exit 1
	}
	return $result
}

# --- 1. Resolve paths ---
if (-not [System.IO.Path]::IsPathRooted($ExtensionPath)) {
	$ExtensionPath = Join-Path (Get-Location).ProviderPath $ExtensionPath
}
if (Test-Path $ExtensionPath -PathType Container) {
	$candidate = Join-Path $ExtensionPath "Configuration.xml"
	if (Test-Path $candidate) { $ExtensionPath = $candidate }
	else { Write-Error "No Configuration.xml in extension directory: $ExtensionPath"; exit 1 }
}
if (-not (Test-Path $ExtensionPath)) { Write-Error "Extension file not found: $ExtensionPath"; exit 1 }
$extResolvedPath = (Resolve-Path $ExtensionPath).ProviderPath
$extDir = Split-Path $extResolvedPath -Parent

if (-not [System.IO.Path]::IsPathRooted($ConfigPath)) {
	$ConfigPath = Join-Path (Get-Location).ProviderPath $ConfigPath
}
if (Test-Path $ConfigPath -PathType Container) {
	$candidate = Join-Path $ConfigPath "Configuration.xml"
	if (Test-Path $candidate) { $ConfigPath = $candidate }
	else { Write-Error "No Configuration.xml in config directory: $ConfigPath"; exit 1 }
}
if (-not (Test-Path $ConfigPath)) { Write-Error "Config file not found: $ConfigPath"; exit 1 }
$cfgResolvedPath = (Resolve-Path $ConfigPath).ProviderPath
$cfgDir = Split-Path $cfgResolvedPath -Parent

# --- 2. Load extension Configuration.xml ---
$script:xmlDoc = New-Object System.Xml.XmlDocument
$script:xmlDoc.PreserveWhitespace = $true
$script:xmlDoc.Load($extResolvedPath)

$script:mdNs = "http://v8.1c.ru/8.3/MDClasses"
$script:xrNs = "http://v8.1c.ru/8.3/xcf/readable"
$script:xsiNs = "http://www.w3.org/2001/XMLSchema-instance"
$script:v8Ns = "http://v8.1c.ru/8.1/data/core"

$root = $script:xmlDoc.DocumentElement

$script:cfgEl = $null
foreach ($child in $root.ChildNodes) {
	if ($child.NodeType -eq 'Element' -and $child.LocalName -eq "Configuration") {
		$script:cfgEl = $child; break
	}
}
if (-not $script:cfgEl) { Write-Error "No <Configuration> element found in extension"; exit 1 }

$script:propsEl = $null
$script:childObjsEl = $null
foreach ($child in $script:cfgEl.ChildNodes) {
	if ($child.NodeType -ne 'Element') { continue }
	if ($child.LocalName -eq "Properties") { $script:propsEl = $child }
	if ($child.LocalName -eq "ChildObjects") { $script:childObjsEl = $child }
}

if (-not $script:propsEl) { Write-Error "No <Properties> element found in extension"; exit 1 }
if (-not $script:childObjsEl) { Write-Error "No <ChildObjects> element found in extension"; exit 1 }

# --- 3. Extract NamePrefix ---
$script:namePrefix = ""
foreach ($child in $script:propsEl.ChildNodes) {
	if ($child.NodeType -eq 'Element' -and $child.LocalName -eq "NamePrefix") {
		$script:namePrefix = $child.InnerText.Trim(); break
	}
}
Info "Extension NamePrefix: $($script:namePrefix)"

# --- 4. Type mappings ---
$childTypeDirMap = @{
	"Catalog"="Catalogs"; "Document"="Documents"; "Enum"="Enums"
	"CommonModule"="CommonModules"; "CommonPicture"="CommonPictures"
	"CommonCommand"="CommonCommands"; "CommonTemplate"="CommonTemplates"
	"ExchangePlan"="ExchangePlans"; "Report"="Reports"; "DataProcessor"="DataProcessors"
	"InformationRegister"="InformationRegisters"; "AccumulationRegister"="AccumulationRegisters"
	"ChartOfCharacteristicTypes"="ChartsOfCharacteristicTypes"
	"ChartOfAccounts"="ChartsOfAccounts"; "AccountingRegister"="AccountingRegisters"
	"ChartOfCalculationTypes"="ChartsOfCalculationTypes"; "CalculationRegister"="CalculationRegisters"
	"BusinessProcess"="BusinessProcesses"; "Task"="Tasks"
	"Subsystem"="Subsystems"; "Role"="Roles"; "Constant"="Constants"
	"FunctionalOption"="FunctionalOptions"; "DefinedType"="DefinedTypes"
	"FunctionalOptionsParameter"="FunctionalOptionsParameters"
	"CommonForm"="CommonForms"; "DocumentJournal"="DocumentJournals"
	"SessionParameter"="SessionParameters"; "StyleItem"="StyleItems"
	"EventSubscription"="EventSubscriptions"; "ScheduledJob"="ScheduledJobs"
	"SettingsStorage"="SettingsStorages"; "FilterCriterion"="FilterCriteria"
	"CommandGroup"="CommandGroups"; "DocumentNumerator"="DocumentNumerators"
	"Sequence"="Sequences"; "ExternalDataSource"="ExternalDataSources"; "IntegrationService"="IntegrationServices"
	"XDTOPackage"="XDTOPackages"; "WebService"="WebServices"
	"HTTPService"="HTTPServices"; "WSReference"="WSReferences"
	"CommonAttribute"="CommonAttributes"; "Style"="Styles"; "Bot"="Bots"; "PaletteColor"="PaletteColors"; "Language"="Languages"
}

# --- 4a. Модули заимствованных объектов ---
# Порядок внутри значения — порядок выгрузки Конфигуратора: сначала «объектный» модуль
# (ObjectModule / RecordSetModule / ValueManagerModule), затем ManagerModule.
$script:moduleKindsByType = @{
	"CommonModule"=@("Module"); "HTTPService"=@("Module"); "WebService"=@("Module")
	"Catalog"=@("ObjectModule","ManagerModule"); "Document"=@("ObjectModule","ManagerModule")
	"Report"=@("ObjectModule","ManagerModule"); "DataProcessor"=@("ObjectModule","ManagerModule")
	"ExchangePlan"=@("ObjectModule","ManagerModule")
	"ChartOfCharacteristicTypes"=@("ObjectModule","ManagerModule")
	"ChartOfAccounts"=@("ObjectModule","ManagerModule")
	"ChartOfCalculationTypes"=@("ObjectModule","ManagerModule")
	"BusinessProcess"=@("ObjectModule","ManagerModule"); "Task"=@("ObjectModule","ManagerModule")
	"InformationRegister"=@("RecordSetModule","ManagerModule")
	"AccumulationRegister"=@("RecordSetModule","ManagerModule")
	"AccountingRegister"=@("RecordSetModule","ManagerModule")
	"CalculationRegister"=@("RecordSetModule","ManagerModule")
	"Sequence"=@("RecordSetModule","ManagerModule")
	"Constant"=@("ValueManagerModule","ManagerModule")
	"Enum"=@("ManagerModule"); "DocumentJournal"=@("ManagerModule")
	"FilterCriterion"=@("ManagerModule")
}
# Типы с ЕДИНСТВЕННЫМ модулем: ради него объект и заимствуют, поэтому файл создаётся молча.
# Отказ — `-Module None`.
$script:autoModuleTypes = @("CommonModule", "HTTPService", "WebService")
$script:moduleKindNames = @("Module", "ObjectModule", "ManagerModule", "RecordSetModule", "ValueManagerModule")

# --- 4b. Russian synonym → English type ---
$synonymMap = @{
	"Справочник"="Catalog"; "Документ"="Document"; "Перечисление"="Enum"
	"ОбщийМодуль"="CommonModule"; "ОбщаяКартинка"="CommonPicture"
	"ОбщаяКоманда"="CommonCommand"; "ОбщийМакет"="CommonTemplate"
	"ПланОбмена"="ExchangePlan"; "Отчет"="Report"; "Отчёт"="Report"
	"Обработка"="DataProcessor"; "РегистрСведений"="InformationRegister"
	"РегистрНакопления"="AccumulationRegister"
	"ПланВидовХарактеристик"="ChartOfCharacteristicTypes"
	"ПланСчетов"="ChartOfAccounts"; "РегистрБухгалтерии"="AccountingRegister"
	"ПланВидовРасчета"="ChartOfCalculationTypes"; "РегистрРасчета"="CalculationRegister"
	"БизнесПроцесс"="BusinessProcess"; "Задача"="Task"
	"Подсистема"="Subsystem"; "Роль"="Role"; "Константа"="Constant"
	"ФункциональнаяОпция"="FunctionalOption"; "ОпределяемыйТип"="DefinedType"
	"ОбщаяФорма"="CommonForm"; "ЖурналДокументов"="DocumentJournal"
	"ПараметрСеанса"="SessionParameter"; "ГруппаКоманд"="CommandGroup"
	"ПодпискаНаСобытие"="EventSubscription"; "РегламентноеЗадание"="ScheduledJob"
	"ОбщийРеквизит"="CommonAttribute"; "ПакетXDTO"="XDTOPackage"
	"HTTPСервис"="HTTPService"; "СервисИнтеграции"="IntegrationService"
}

# --- 5. Canonical type order (46 types) ---
$script:typeOrder = @(
	"Language","Subsystem","StyleItem","Style",
	"CommonPicture","SessionParameter","Role","CommonTemplate",
	"FilterCriterion","CommonModule","CommonAttribute","ExchangePlan",
	"XDTOPackage","WebService","HTTPService","WSReference",
	"EventSubscription","ScheduledJob","SettingsStorage","FunctionalOption",
	"FunctionalOptionsParameter","DefinedType","Bot","PaletteColor","CommonCommand","CommandGroup",
	"Constant","CommonForm","Catalog","Document",
	"DocumentNumerator","Sequence","DocumentJournal","Enum",
	"Report","DataProcessor","InformationRegister","AccumulationRegister",
	"ChartOfCharacteristicTypes","ChartOfAccounts","AccountingRegister",
	"ChartOfCalculationTypes","CalculationRegister",
	"BusinessProcess","Task","ExternalDataSource","IntegrationService"
)

# --- 6. GeneratedType patterns per type ---
$script:generatedTypes = @{
	"Catalog" = @(
		@{ prefix = "CatalogObject";    category = "Object" }
		@{ prefix = "CatalogRef";       category = "Ref" }
		@{ prefix = "CatalogSelection"; category = "Selection" }
		@{ prefix = "CatalogList";      category = "List" }
		@{ prefix = "CatalogManager";   category = "Manager" }
	)
	"Document" = @(
		@{ prefix = "DocumentObject";    category = "Object" }
		@{ prefix = "DocumentRef";       category = "Ref" }
		@{ prefix = "DocumentSelection"; category = "Selection" }
		@{ prefix = "DocumentList";      category = "List" }
		@{ prefix = "DocumentManager";   category = "Manager" }
	)
	"Enum" = @(
		@{ prefix = "EnumRef";     category = "Ref" }
		@{ prefix = "EnumManager"; category = "Manager" }
		@{ prefix = "EnumList";    category = "List" }
	)
	"Constant" = @(
		@{ prefix = "ConstantManager";      category = "Manager" }
		@{ prefix = "ConstantValueManager"; category = "ValueManager" }
		@{ prefix = "ConstantValueKey";     category = "ValueKey" }
	)
	"InformationRegister" = @(
		@{ prefix = "InformationRegisterRecord";        category = "Record" }
		@{ prefix = "InformationRegisterManager";       category = "Manager" }
		@{ prefix = "InformationRegisterSelection";     category = "Selection" }
		@{ prefix = "InformationRegisterList";          category = "List" }
		@{ prefix = "InformationRegisterRecordSet";     category = "RecordSet" }
		@{ prefix = "InformationRegisterRecordKey";     category = "RecordKey" }
		@{ prefix = "InformationRegisterRecordManager"; category = "RecordManager" }
	)
	"AccumulationRegister" = @(
		@{ prefix = "AccumulationRegisterRecord";    category = "Record" }
		@{ prefix = "AccumulationRegisterManager";   category = "Manager" }
		@{ prefix = "AccumulationRegisterSelection"; category = "Selection" }
		@{ prefix = "AccumulationRegisterList";      category = "List" }
		@{ prefix = "AccumulationRegisterRecordSet"; category = "RecordSet" }
		@{ prefix = "AccumulationRegisterRecordKey"; category = "RecordKey" }
	)
	"AccountingRegister" = @(
		@{ prefix = "AccountingRegisterRecord";        category = "Record" }
		@{ prefix = "AccountingRegisterExtDimensions"; category = "ExtDimensions" }
		@{ prefix = "AccountingRegisterManager";   category = "Manager" }
		@{ prefix = "AccountingRegisterSelection"; category = "Selection" }
		@{ prefix = "AccountingRegisterList";      category = "List" }
		@{ prefix = "AccountingRegisterRecordSet"; category = "RecordSet" }
		@{ prefix = "AccountingRegisterRecordKey"; category = "RecordKey" }
	)
	"CalculationRegister" = @(
		@{ prefix = "CalculationRegisterRecord";    category = "Record" }
		@{ prefix = "CalculationRegisterManager";   category = "Manager" }
		@{ prefix = "CalculationRegisterSelection"; category = "Selection" }
		@{ prefix = "CalculationRegisterList";      category = "List" }
		@{ prefix = "CalculationRegisterRecordSet"; category = "RecordSet" }
		@{ prefix = "CalculationRegisterRecordKey"; category = "RecordKey" }
		@{ prefix = "RecalculationsManager";        category = "Recalcs" }
	)
	"ChartOfAccounts" = @(
		@{ prefix = "ChartOfAccountsObject";    category = "Object" }
		@{ prefix = "ChartOfAccountsRef";       category = "Ref" }
		@{ prefix = "ChartOfAccountsSelection"; category = "Selection" }
		@{ prefix = "ChartOfAccountsList";      category = "List" }
		@{ prefix = "ChartOfAccountsManager";   category = "Manager" }
		@{ prefix = "ChartOfAccountsExtDimensionTypes";    category = "ExtDimensionTypes" }
		@{ prefix = "ChartOfAccountsExtDimensionTypesRow"; category = "ExtDimensionTypesRow" }
	)
	"ChartOfCharacteristicTypes" = @(
		@{ prefix = "ChartOfCharacteristicTypesObject";    category = "Object" }
		@{ prefix = "ChartOfCharacteristicTypesRef";       category = "Ref" }
		@{ prefix = "ChartOfCharacteristicTypesSelection"; category = "Selection" }
		@{ prefix = "ChartOfCharacteristicTypesList";      category = "List" }
		@{ prefix = "Characteristic";                      category = "Characteristic" }
		@{ prefix = "ChartOfCharacteristicTypesManager";   category = "Manager" }
	)
	"ChartOfCalculationTypes" = @(
		@{ prefix = "ChartOfCalculationTypesObject";    category = "Object" }
		@{ prefix = "ChartOfCalculationTypesRef";       category = "Ref" }
		@{ prefix = "ChartOfCalculationTypesSelection"; category = "Selection" }
		@{ prefix = "ChartOfCalculationTypesList";      category = "List" }
		@{ prefix = "ChartOfCalculationTypesManager";   category = "Manager" }
		@{ prefix = "DisplacingCalculationTypes";       category = "DisplacingCalculationTypes" }
		@{ prefix = "DisplacingCalculationTypesRow";    category = "DisplacingCalculationTypesRow" }
		@{ prefix = "BaseCalculationTypes";             category = "BaseCalculationTypes" }
		@{ prefix = "BaseCalculationTypesRow";          category = "BaseCalculationTypesRow" }
		@{ prefix = "LeadingCalculationTypes";          category = "LeadingCalculationTypes" }
		@{ prefix = "LeadingCalculationTypesRow";       category = "LeadingCalculationTypesRow" }
	)
	"BusinessProcess" = @(
		@{ prefix = "BusinessProcessObject";    category = "Object" }
		@{ prefix = "BusinessProcessRef";       category = "Ref" }
		@{ prefix = "BusinessProcessSelection"; category = "Selection" }
		@{ prefix = "BusinessProcessList";      category = "List" }
		@{ prefix = "BusinessProcessManager";   category = "Manager" }
		@{ prefix = "BusinessProcessRoutePointRef"; category = "RoutePointRef" }
	)
	"Task" = @(
		@{ prefix = "TaskObject";    category = "Object" }
		@{ prefix = "TaskRef";       category = "Ref" }
		@{ prefix = "TaskSelection"; category = "Selection" }
		@{ prefix = "TaskList";      category = "List" }
		@{ prefix = "TaskManager";   category = "Manager" }
	)
	"ExchangePlan" = @(
		@{ prefix = "ExchangePlanObject";    category = "Object" }
		@{ prefix = "ExchangePlanRef";       category = "Ref" }
		@{ prefix = "ExchangePlanSelection"; category = "Selection" }
		@{ prefix = "ExchangePlanList";      category = "List" }
		@{ prefix = "ExchangePlanManager";   category = "Manager" }
	)
	"DocumentJournal" = @(
		@{ prefix = "DocumentJournalSelection"; category = "Selection" }
		@{ prefix = "DocumentJournalList";      category = "List" }
		@{ prefix = "DocumentJournalManager";   category = "Manager" }
	)
	"Report" = @(
		@{ prefix = "ReportObject";  category = "Object" }
		@{ prefix = "ReportManager"; category = "Manager" }
	)
	"DataProcessor" = @(
		@{ prefix = "DataProcessorObject";  category = "Object" }
		@{ prefix = "DataProcessorManager"; category = "Manager" }
	)
	"DefinedType" = @(
		@{ prefix = "DefinedType"; category = "DefinedType" }
	)
	"ExternalDataSource" = @(
		@{ prefix = "ExternalDataSourceManager";       category = "Manager" }
		@{ prefix = "ExternalDataSourceTablesManager"; category = "TablesManager" }
		@{ prefix = "ExternalDataSourceCubesManager";  category = "CubesManager" }
	)
	"Sequence" = @(
		@{ prefix = "SequenceRecord";    category = "Record" }
		@{ prefix = "SequenceManager";   category = "Manager" }
		@{ prefix = "SequenceRecordSet"; category = "RecordSet" }
	)
	"FilterCriterion" = @(
		@{ prefix = "FilterCriterionManager"; category = "Manager" }
		@{ prefix = "FilterCriterionList";    category = "List" }
	)
	"SettingsStorage" = @(
		@{ prefix = "SettingsStorageManager"; category = "Manager" }
	)
	"IntegrationService" = @(
		@{ prefix = "IntegrationServiceManager"; category = "Manager" }
	)
	"WSReference" = @(
		@{ prefix = "WSReferenceManager"; category = "Manager" }
	)
}

# Types that need ChildObjects element — fallback when the source object cannot be probed.
# The platform emits <ChildObjects> for every container type even when empty, and rejects
# the file without it ("ожидаемое ChildObjects"); primary signal is the source object itself.
$typesWithChildObjects = @(
	"Catalog","Document","ExchangePlan","ChartOfAccounts",
	"ChartOfCharacteristicTypes","ChartOfCalculationTypes",
	"BusinessProcess","Task","Enum",
	"InformationRegister","AccumulationRegister","AccountingRegister","CalculationRegister",
	"DataProcessor","Report","DocumentJournal","FilterCriterion","SettingsStorage",
	"Sequence","HTTPService","WebService","IntegrationService","Subsystem"
)

# CommonModule properties to copy from source
$commonModuleProps = @("Global","ClientManagedApplication","Server","ExternalConnection","ClientOrdinaryApplication","ServerCall")

# Свойства объекта, от которых зависит существование стандартного поля: без них платформа
# отвергает загрузку — «Неверный путь к данным». Конфигуратор переносит ровно их (эталоны
# Issue66Example7_1 и Issue66Example2). Проверено сплошным прогоном по типам: у регистра сведений
# без InformationRegisterPeriodicity не разрешается «Запись.Period».
# Тем же путём переносится код языка: платформа принимает заимствованный язык и без него, но
# конфигуратор пишет LanguageCode у любого заимствованного языка, основного и неосновного (замер 8.3.24).
$script:typeGateProps = @{
	"InformationRegister" = @("InformationRegisterPeriodicity","WriteMode")
	"Language" = @("LanguageCode")
}
# Кодовые свойства наследуются при обычном заимствовании: без них платформа не применяет
# расширение с собственными предопределёнными элементами. У ПВХ нет CodeType.
$script:inheritedCodeProps = @{
	"Catalog" = @("CodeLength","CodeType","CodeAllowedLength")
	"ChartOfCharacteristicTypes" = @("CodeLength","CodeAllowedLength")
}
# Владельцы справочника — список <xr:Item>, а не скаляр: переносится фрагментом, как __TypeXml
$script:typesWithOwners = @("Catalog","ChartOfCharacteristicTypes")

# Standard system fields to skip when collecting DataPath references
$script:standardFields = @("Code","Description","Ref","Parent","DeletionMark","Predefined","IsFolder","LineNumber","RowsCount","PredefinedDataName")

# --- 7. XML manipulation helpers (from cf-edit) ---
function Get-ChildIndent($container) {
	foreach ($child in $container.ChildNodes) {
		if ($child.NodeType -eq 'Whitespace' -or $child.NodeType -eq 'SignificantWhitespace') {
			if ($child.Value -match '^\r?\n(\t+)$') { return $Matches[1] }
			if ($child.Value -match '^\r?\n(\t+)') { return $Matches[1] }
		}
	}
	$depth = 0; $current = $container
	while ($current -and $current -ne $script:xmlDoc.DocumentElement) { $depth++; $current = $current.ParentNode }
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

function Expand-SelfClosingElement($container, $parentIndent) {
	if (-not $container.HasChildNodes -or $container.IsEmpty) {
		$closeWs = $script:xmlDoc.CreateWhitespace("`r`n$parentIndent")
		$container.AppendChild($closeWs) | Out-Null
	}
}

# --- 7b. Detect format version ---

function Detect-FormatVersion([string]$dir) {
	$d = $dir
	while ($d) {
		# Автономная внешняя обработка/отчёт: своего Configuration.xml у неё нет, версию несёт
		# корень самой обработки. Без этого форма и макет внутри обработки 2.21 писались бы 2.17.
		$extPath = "$d.xml"
		if (Test-Path $extPath) {
			$extText = [System.IO.File]::ReadAllText($extPath, [System.Text.Encoding]::UTF8)
			$extHead = $extText.Substring(0, [Math]::Min(2000, $extText.Length))
			if ($extHead -match '<(ExternalDataProcessor|ExternalReport)[ >]' -and $extHead -match '<MetaDataObject[^>]+version="(\d+\.\d+)"') { return $Matches[1] }
		}
		$cfgPath = Join-Path $d "Configuration.xml"
		if (Test-Path $cfgPath) {
			$cfgText = [System.IO.File]::ReadAllText($cfgPath, [System.Text.Encoding]::UTF8)
			# Длину среза берём по СТРОКЕ, а не по размеру файла: размер в БАЙТАХ, Substring считает
			# СИМВОЛЫ, и на кириллице байт больше — короткий Configuration.xml ронял навык исключением.
			$head = $cfgText.Substring(0, [Math]::Min(2000, $cfgText.Length))
			if ($head -match '<MetaDataObject[^>]+version="(\d+\.\d+)"') { return $Matches[1] }
		}
		$parent = Split-Path $d -Parent
		if ($parent -eq $d) { break }
		$d = $parent
	}
	return "2.17"
}

$script:formatVersion = Detect-FormatVersion $extDir

# --- 8. Namespaces declaration for object XML ---
$script:xmlnsDecl = 'xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:app="http://v8.1c.ru/8.2/managed-application/core" xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config" xmlns:cmi="http://v8.1c.ru/8.2/managed-application/cmi" xmlns:ent="http://v8.1c.ru/8.1/data/enterprise" xmlns:lf="http://v8.1c.ru/8.2/managed-application/logform" xmlns:style="http://v8.1c.ru/8.1/data/ui/style" xmlns:sys="http://v8.1c.ru/8.1/data/ui/fonts/system" xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:v8ui="http://v8.1c.ru/8.1/data/ui" xmlns:web="http://v8.1c.ru/8.1/data/ui/colors/web" xmlns:win="http://v8.1c.ru/8.1/data/ui/colors/windows" xmlns:xen="http://v8.1c.ru/8.3/xcf/enums" xmlns:xpr="http://v8.1c.ru/8.3/xcf/predef" xmlns:xr="http://v8.1c.ru/8.3/xcf/readable" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'

# Версия формата как число для сравнений: "2.20" → 220, "2.9" → 209.
# Строковое сравнение здесь неверно ("2.9" > "2.17" лексикографически) — известная ловушка.
function Get-FormatRank([string]$ver) {
	if ($ver -match '^(\d+)\.(\d+)$') { return [int]$Matches[1] * 100 + [int]$Matches[2] }
	return 0
}

# 2.21 (8.5) добавила в шапку пространство палитры — ради <Color> у значений перечисления.
# Вставляем НА МЕСТО (после lf, перед style): платформа держит объявления по алфавиту,
# дописать в конец нельзя.
if ((Get-FormatRank $script:formatVersion) -ge 221) {
	$script:xmlnsDecl = $script:xmlnsDecl -replace ' xmlns:style=', ' xmlns:pal="http://v8.1c.ru/8.1/data/ui/colors/palette" xmlns:style='
}

# --- 9. Parse -Object into items ---
if ($Check -and $Actualize) {
	Write-Error "-Check and -Actualize cannot be combined"
	exit 1
}
if (($Check -or $Actualize) -and ($Module -or $BorrowMainAttribute)) {
	Write-Error "-Check and -Actualize cannot be combined with -Module or -BorrowMainAttribute"
	exit 1
}
$items = @()
if ($Object) {
	foreach ($part in $Object.Split(";;")) {
		$trimmed = $part.Trim()
		if ($trimmed) { $items += $trimmed }
	}
}

if ($items.Count -eq 0 -and -not ($Check -or $Actualize)) {
	Write-Error "No objects specified in -Object"
	exit 1
}

# --- 9b. Validate -BorrowMainAttribute ---
if ($BorrowMainAttribute) {
	if ($BorrowMainAttribute -notin @("Form","All")) {
		Write-Error "-BorrowMainAttribute accepts 'Form' or 'All' (default: Form)"
		exit 1
	}
	# Validate: only with a form — .Form. pattern or a common form
	$hasForm = $false
	foreach ($item in $items) { if ($item -match '\.Form\.' -or $item -match '^(CommonForm|ОбщаяФорма)\.') { $hasForm = $true; break } }
	if (-not $hasForm) {
		Write-Error "-BorrowMainAttribute requires a form in -Object (e.g. 'Catalog.X.Form.Y')"
		exit 1
	}
}

# --- 9c. Validate -Module ---
$script:requestedModules = @()
$script:noModule = $false
if ($Module) {
	foreach ($raw in ($Module -split '[,;]')) {
		$kind = $raw.Trim()
		if (-not $kind) { continue }
		# Сравнение РЕГИСТРОНЕЗАВИСИМОЕ явно (-ieq): в py-порте это отдельная ветка, и молчаливое
		# расхождение портов на «none» ловится только глазами.
		if ($kind -ieq "None") { $script:noModule = $true; continue }
		$canon = @($script:moduleKindNames | Where-Object { $_ -ieq $kind })
		if ($canon.Count -eq 0) {
			Write-Error "Неизвестный вид модуля '$kind'. Допустимо: $($script:moduleKindNames -join ', '), None"
			exit 1
		}
		$script:requestedModules += $canon[0]
	}
	if ($script:noModule -and $script:requestedModules.Count -gt 0) {
		Write-Error "-Module None нельзя сочетать с видами модулей"
		exit 1
	}
}

# Какие модули создать для объекта. Тип с единственным модулем получает его всегда — уточнять
# там нечего; -Module разбирает только неоднозначные типы. Иначе батч смешанных типов
# (`CommonModule.X ;; Catalog.Y`) не выражался бы одним вызовом.
function Resolve-ModuleKinds {
	param([string]$typeName)

	if ($script:noModule) { return @() }
	$allowed = @($script:moduleKindsByType[$typeName])
	if ($allowed.Count -eq 0) { return @() }

	if ($script:autoModuleTypes -contains $typeName) { return @($allowed[0]) }
	if ($script:requestedModules.Count -eq 0) { return @() }

	# Порядок берём из таблицы типа, а не из порядка ключей в -Module.
	$selected = @($allowed | Where-Object { $script:requestedModules -contains $_ })
	if ($selected.Count -eq 0) {
		Warn "  Тип $typeName не имеет запрошенных модулей — пропущено. Допустимо: $($allowed -join ', ')"
	}
	return $selected
}

# --- 10. Helper: read source object XML ---
# Имена реквизитов исходного объекта → uuid: реквизиты, ТЧ, измерения и ресурсы регистра, реквизиты
# ТЧ — ключом «ТЧ.Реквизит». Нужны для кода пути в связях формы (см. Resolve-LinkDataPath).
function Get-SourceAttributeUuids {
	param([string]$typeName, [string]$objName)

	$result = @{}
	$dirName = $childTypeDirMap[$typeName]
	if (-not $dirName) { return $result }
	$srcFile = Join-Path (Join-Path $cfgDir $dirName) "${objName}.xml"
	if (-not (Test-Path $srcFile)) { return $result }

	$doc = New-Object System.Xml.XmlDocument
	$doc.PreserveWhitespace = $false
	$doc.Load($srcFile)
	$objEl = $null
	foreach ($c in $doc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $objEl = $c; break }
	}
	if (-not $objEl) { return $result }
	$childObjects = $objEl.SelectSingleNode("*[local-name()='ChildObjects']")
	if (-not $childObjects) { return $result }
	foreach ($child in $childObjects.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		if ($child.LocalName -notin @('Attribute','TabularSection','Dimension','Resource')) { continue }
		$uuid = $child.GetAttribute("uuid")
		$nameNode = $child.SelectSingleNode("*[local-name()='Properties']/*[local-name()='Name']")
		if (-not ($uuid -and $nameNode)) { continue }
		$name = $nameNode.InnerText.Trim()
		$result[$name] = $uuid
		if ($child.LocalName -ne 'TabularSection') { continue }
		foreach ($tsAttr in @($child.SelectNodes("*[local-name()='ChildObjects']/*[local-name()='Attribute']"))) {
			$tsUuid = $tsAttr.GetAttribute("uuid")
			$tsName = $tsAttr.SelectSingleNode("*[local-name()='Properties']/*[local-name()='Name']")
			if ($tsUuid -and $tsName) { $result["$name.$($tsName.InnerText.Trim())"] = $tsUuid }
		}
	}
	return $result
}

function Read-SourceObjectFile {
	param([string]$srcFile, [string]$typeName)

	if (-not (Test-Path $srcFile)) {
		Write-Error "Source object not found: $srcFile"
		exit 1
	}

	$srcDoc = New-Object System.Xml.XmlDocument
	$srcDoc.PreserveWhitespace = $false
	$srcDoc.Load($srcFile)

	$srcNs = New-Object System.Xml.XmlNamespaceManager($srcDoc.NameTable)
	$srcNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")
	$srcNs.AddNamespace("xr", "http://v8.1c.ru/8.3/xcf/readable")

	# Find the type element (e.g. <Catalog uuid="...">)
	$srcRoot = $srcDoc.DocumentElement
	$srcEl = $null
	foreach ($c in $srcRoot.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $srcEl = $c; break }
	}
	if (-not $srcEl) {
		Write-Error "No metadata element found in $srcFile"
		exit 1
	}

	# Extract uuid
	$srcUuid = $srcEl.GetAttribute("uuid")
	if (-not $srcUuid) {
		Write-Error "No uuid attribute on source element in $srcFile"
		exit 1
	}

	# Extract properties for CommonModule
	$srcProps = @{}
	$propsNode = $srcEl.SelectSingleNode("md:Properties", $srcNs)
	if ($propsNode) {
		foreach ($propName in $commonModuleProps) {
			$propNode = $propsNode.SelectSingleNode("md:${propName}", $srcNs)
			if ($propNode) {
				$srcProps[$propName] = $propNode.InnerText.Trim()
			}
		}
		# DefinedType: carry the <Type> definition. A type alias is meaningless as a bare shell —
		# the platform needs its underlying type (e.g. to know a column is a summable Number for totals).
		if ($typeName -eq "DefinedType") {
			$typeNode = $propsNode.SelectSingleNode("md:Type", $srcNs)
			if ($typeNode) {
				$srcProps["__TypeXml"] = [regex]::Replace($typeNode.OuterXml, '\s+xmlns(?::\w+)?="[^"]*"', '')
			}
		}
		# Владельцы: стандартное поле «Owner» появляется у справочника, только если задан Owners
		if ($script:typesWithOwners -ccontains $typeName) {
			$ownersNode = $propsNode.SelectSingleNode("md:Owners", $srcNs)
			if ($ownersNode -and $ownersNode.HasChildNodes) {
				$srcProps["__OwnersXml"] = [regex]::Replace($ownersNode.OuterXml, '\s+xmlns(?::\w+)?="[^"]*"', '')
			}
		}
		# Скалярные свойства, включающие стандартные поля своего типа
		foreach ($gp in @($script:typeGateProps[$typeName])) {
			if (-not $gp) { continue }
			$gpNode = $propsNode.SelectSingleNode("md:${gp}", $srcNs)
			if ($gpNode) { $srcProps[$gp] = $gpNode.InnerText.Trim() }
		}
		# Кодовые свойства наследуются (см. $script:inheritedCodeProps)
		foreach ($cp in @($script:inheritedCodeProps[$typeName])) {
			if (-not $cp) { continue }
			$cpNode = $propsNode.SelectSingleNode("md:${cp}", $srcNs)
			if ($cpNode) { $srcProps[$cp] = $cpNode.InnerText.Trim() }
		}
	}

	# Whether the platform emits <ChildObjects> for this type — the source object is the ground truth
	$srcProps["__HasChildObjects"] = ($srcEl.SelectSingleNode("md:ChildObjects", $srcNs) -ne $null)

	return @{
		Uuid = $srcUuid
		Properties = $srcProps
		Element = $srcEl
		NsManager = $srcNs
	}
}

# Источник верхнего уровня: <cfgDir>/<каталог типа>/<Имя>.xml. Вложенная подсистема лежит глубже —
# путь считает Get-SubsystemRelPath, чтение общее (Read-SourceObjectFile).
function Read-SourceObject {
	param([string]$typeName, [string]$objName)

	$dirName = $childTypeDirMap[$typeName]
	if (-not $dirName) {
		Write-Error "Unknown type '$typeName'"
		exit 1
	}
	$srcFile = Join-Path (Join-Path $cfgDir $dirName) "${objName}.xml"
	return Read-SourceObjectFile $srcFile $typeName
}

# --- 10b. Helper: read source form UUID ---
function Read-SourceFormUuid {
	param([string]$typeName, [string]$objName, [string]$formName)

	$dirName = $childTypeDirMap[$typeName]
	# Общая форма — сама объект конфигурации: её описание лежит рядом с другими, а не в Forms владельца
	$srcFile = if ($typeName -eq 'CommonForm') { Join-Path (Join-Path $cfgDir $dirName) "${objName}.xml" }
		else { Join-Path (Join-Path (Join-Path (Join-Path $cfgDir $dirName) $objName) "Forms") "${formName}.xml" }
	if (-not (Test-Path $srcFile)) {
		Write-Error "Source form not found: $srcFile"
		exit 1
	}

	$srcDoc = New-Object System.Xml.XmlDocument
	$srcDoc.PreserveWhitespace = $false
	$srcDoc.Load($srcFile)

	$srcEl = $null
	foreach ($c in $srcDoc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $srcEl = $c; break }
	}
	if (-not $srcEl) {
		Write-Error "No metadata element found in source form: $srcFile"
		exit 1
	}

	$srcUuid = $srcEl.GetAttribute("uuid")
	if (-not $srcUuid) {
		Write-Error "No uuid attribute on source form element: $srcFile"
		exit 1
	}

	return $srcUuid
}

# --- 10c. Helper: borrow a form ---
function Borrow-Form {
	param([string]$typeName, [string]$objName, [string]$formName, [switch]$BorrowMainAttr, [switch]$RenderOnly, [switch]$Rebuild)

	$dirName = $childTypeDirMap[$typeName]
	$enc = New-Object System.Text.UTF8Encoding($true)

	# Общая форма — сама объект конфигурации: описание CommonForms/<Имя>.xml с корнем <CommonForm>,
	# тело CommonForms/<Имя>/Ext/Form.xml, регистрация в Configuration.xml. Форма объекта — в Forms
	# владельца. Остальное (скелет, BaseForm, связи, оформление, картинки) одинаково (эталон УТ link).
	$isCommonForm = $typeName -eq 'CommonForm'
	# Уже заимствованная общая форма (в т.ч. оболочкой от прежних версий навыка) в Configuration.xml
	# уже есть — повторно не регистрируем
	$commonFormRegistered = $isCommonForm -and (Test-ObjectAdopted $typeName $objName)
	if ($isCommonForm) {
		$srcFormDir = Join-Path (Join-Path $cfgDir $dirName) $objName
		$formMetaFile = Join-Path (Join-Path $extDir $dirName) "${objName}.xml"
		$extFormDir = Join-Path (Join-Path $extDir $dirName) $objName
		$formMetaTag = 'CommonForm'
	} else {
		$srcFormDir = Join-Path (Join-Path (Join-Path (Join-Path $cfgDir $dirName) $objName) "Forms") $formName
		$formMetaFile = Join-Path (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms") "${formName}.xml"
		$extFormDir = Join-Path (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms") $formName
		$formMetaTag = 'Form'
	}
	if (-not $RenderOnly -and (Test-Path -LiteralPath $formMetaFile) -and -not (Test-XmlFileAdopted $formMetaFile)) {
		$formLabel = if ($isCommonForm) { "$typeName.$objName" } else { "$typeName.$objName.Form.$formName" }
		Fail-OwnObjectConflict $formLabel
	}

	# 1. Read source form UUID
	# -RenderOnly: только текст Form.xml по текущему источнику — для сравнения с заимствованной
	# формой; ничего не пишет и попутно ничего не заимствует
	$formUuid = Read-SourceFormUuid $typeName $objName $formName
	if (-not $RenderOnly) { Info "  Source form UUID: $formUuid" }

	# 2. Read source Form.xml content
	$srcFormXmlPath = Join-Path $srcFormDir "Ext/Form.xml"
	if (-not (Test-Path $srcFormXmlPath)) {
		Write-Error "Source Form.xml not found: $srcFormXmlPath"
		exit 1
	}
	$srcFormContent = [System.IO.File]::ReadAllText($srcFormXmlPath, $enc)

	# 3. Generate form metadata XML (ФормаЭлемента.xml).
	# If the wrapper was already borrowed, reuse its uuid so re-borrow is idempotent
	# (regenerating it would churn the form's identity on every rerun).
	$newFormUuid = ""
	if (Test-Path $formMetaFile) {
		try {
			$existingDoc = New-Object System.Xml.XmlDocument
			$existingDoc.Load($formMetaFile)
			$existingFormNode = $existingDoc.DocumentElement.SelectSingleNode("*[local-name()='$formMetaTag']")
			if ($existingFormNode) {
				$existingUuid = $existingFormNode.GetAttribute("uuid")
				if ($existingUuid) { $newFormUuid = $existingUuid }
			}
		} catch { }
	}
	if (-not $newFormUuid) { $newFormUuid = [guid]::NewGuid().ToString() }
	$formMetaSb = New-Object System.Text.StringBuilder
	$formMetaSb.AppendLine("<?xml version=`"1.0`" encoding=`"UTF-8`"?>") | Out-Null
	$formMetaSb.AppendLine("<MetaDataObject $($script:xmlnsDecl) version=`"$($script:formatVersion)`">") | Out-Null
	$formMetaSb.AppendLine("`t<$formMetaTag uuid=`"${newFormUuid}`">") | Out-Null
	$formMetaSb.AppendLine("`t`t<InternalInfo/>") | Out-Null
	$formMetaSb.AppendLine("`t`t<Properties>") | Out-Null
	$formMetaSb.AppendLine("`t`t`t<ObjectBelonging>Adopted</ObjectBelonging>") | Out-Null
	$formMetaSb.AppendLine("`t`t`t<Name>${formName}</Name>") | Out-Null
	$formMetaSb.AppendLine("`t`t`t<Comment/>") | Out-Null
	$formMetaSb.AppendLine("`t`t`t<ExtendedConfigurationObject>${formUuid}</ExtendedConfigurationObject>") | Out-Null
	$formMetaSb.AppendLine("`t`t`t<FormType>Managed</FormType>") | Out-Null
	$formMetaSb.AppendLine("`t`t</Properties>") | Out-Null
	$formMetaSb.AppendLine("`t</$formMetaTag>") | Out-Null
	$formMetaSb.Append("</MetaDataObject>") | Out-Null

	# 4. Create directories
	$formMetaDir = Split-Path $formMetaFile -Parent
	if (-not $RenderOnly -and -not (Test-Path $formMetaDir)) {
		New-Item -ItemType Directory -Path $formMetaDir -Force | Out-Null
	}

	# Write form metadata
	# -Rebuild: форма уже заимствована — пересобирается только Form.xml, метаданные и регистрация как есть
	if (-not $RenderOnly -and -not $Rebuild) {
		[System.IO.File]::WriteAllText($formMetaFile, $formMetaSb.ToString(), $enc)
		Info "  Created: $formMetaFile"
	}

	# 5. Generate Form.xml with BaseForm (visual elements only)
	# Parse source Form.xml as XmlDocument
	$srcFormDoc = New-Object System.Xml.XmlDocument
	$srcFormDoc.PreserveWhitespace = $true
	$srcFormDoc.Load($srcFormXmlPath)
	$srcFormEl = $srcFormDoc.DocumentElement

	# Borrowed form must use the extension's format version (not the source form's), so the whole
	# extension stays uniform — otherwise the platform rejects the import on a version mismatch
	# (e.g. a 2.13 form inside a 2.17 extension). The platform itself upgrades the form to the root version.
	$formVersion = $script:formatVersion

	# Find direct children: form properties, AutoCommandBar, ChildItems.
	# Секции формы отбираются по имени, а не по позиции: свойства лежат и до, и после <CommandSet>
	# (корпусная проверка: у всех 794 форм документов ERP с CommandSet он стоит раньше AutoCommandBar,
	# а AutoTime/UsePostingMode/RepostOnWrite — после него). Позиционная отсечка теряла весь хвост,
	# и платформа молча подставляла дефолты вместо потерянных свойств.
	$srcAutoCmd = $null
	$srcChildItems = $null
	$formProps = @()
	foreach ($fc in $srcFormEl.ChildNodes) {
		if ($fc.NodeType -ne 'Element') { continue }
		if ($fc.LocalName -eq 'AutoCommandBar' -and -not $srcAutoCmd) {
			$srcAutoCmd = $fc; continue
		}
		if ($fc.LocalName -eq 'ChildItems' -and -not $srcChildItems) {
			$srcChildItems = $fc; continue
		}
		# Структурные секции: в расширении их содержимое недействительно (обработчики, команды и
		# параметры базовой формы, ссылки командного интерфейса на команды базовой конфигурации).
		if ($script:formStructuralSections -ccontains $fc.LocalName) { continue }
		# Свойства, значение которых — имя реквизита формы. Реквизиты в заимствованную форму не
		# переносятся, поэтому Конфигуратор такие свойства выбрасывает (проверено на форме отчёта:
		# ReportResult и DetailsData выброшены, CustomSettingsFolder — имя элемента — сохранён).
		if ($script:formAttributeRefProps -ccontains $fc.LocalName) { continue }
		$formProps += $fc.OuterXml
	}

	# Get OuterXml and strip redundant namespace redeclarations (they're on root <Form>)
	$nsStripPattern = '\s+xmlns(?::\w+)?="[^"]*"'

	# Основной реквизит исходной формы: его имя — корень путей к данным, которые нужно сохранить
	# («Объект.» у формы объекта, «Список.» у формы списка, «Запись.» у формы записи регистра)
	# Имя основного реквизита источника нужно в обоих режимах: по нему опознаётся корень путей
	# в ссылках параметров выбора. А $mainAttrName управляет вырезанием привязок и потому остаётся
	# пустым в скелетном режиме — там привязки снимаются все.
	$srcMainInfo = Get-MainAttributeInfo $srcFormEl $nsStripPattern
	$srcMainAttrName = if ($srcMainInfo) { $srcMainInfo.Name } else { "" }
	$formAttrIds = Get-FormAttributeIds $srcFormEl
	# Условное оформление формы Конфигуратор копирует как есть в обе части, внутрь <Attributes>
	# после реквизитов — и без основного реквизита тоже; ссылки на незаимствованные реквизиты формы
	# платформа принимает (эталоны УТ StdPic, StdPic_WithMain, CAStyle, УНФ Номенклатура)
	$srcCondAppearance = $srcFormEl.SelectSingleNode("*[local-name()='Attributes']/*[local-name()='ConditionalAppearance']")
	$srcCondAppearanceXml = if ($srcCondAppearance) { [regex]::Replace($srcCondAppearance.OuterXml, $nsStripPattern, '') } else { "" }
	$mainAttrInfo = if ($BorrowMainAttr) { $srcMainInfo } else { $null }
	$mainAttrName = if ($mainAttrInfo) { $mainAttrInfo.Name } else { "" }
	if ($BorrowMainAttr -and -not $mainAttrInfo -and -not $RenderOnly) {
		Warn "  У формы нет основного реквизита — -BorrowMainAttribute проигнорирован"
	}

	# Имена реквизитов объекта нужны в обоих режимах: без заимствования — для кода пути в связях
	# формы, с заимствованием — чтобы отличить реквизит (разрешается текстом) от стандартного поля
	# У общей формы реквизиты берутся у владельца, выведенного из типа основного реквизита;
	# у набора констант — ничего: код пути на константу не измерен, связь без основного реквизита
	# вырезается с предупреждением, с ним — остаётся текстом
	if ($isCommonForm) {
		$cfOwner = Resolve-CommonFormOwner $srcFormEl
		$srcAttrUuids = @{}
		if ($cfOwner -and $cfOwner.Kind -eq 'Object') {
			$srcAttrUuids = Get-SourceAttributeUuids $cfOwner.TypeName $cfOwner.ObjName
		} elseif ($cfOwner -and $cfOwner.Kind -eq 'Constants') {
			# Константы, на которые есть пути: с основным реквизитом путь на заимствованную — текстом
			foreach ($cName in @((Collect-FormDataPaths $srcFormXmlPath $cfOwner.MainName).FirstLevel.Keys)) {
				$cFile = Join-Path (Join-Path $cfgDir "Constants") "${cName}.xml"
				if (-not (Test-Path $cFile)) { continue }
				$cm = [regex]::Match([System.IO.File]::ReadAllText($cFile), '<Constant uuid="([^"]+)"')
				if ($cm.Success) { $srcAttrUuids[$cName] = $cm.Groups[1].Value }
			}
		}
	} else {
		$maObj = Resolve-MainAttributeObject $srcFormEl $typeName $objName
		$srcAttrUuids = Get-SourceAttributeUuids $maObj.TypeName $maObj.ObjName
	}
	# Реквизиты объекта, которые попадут в расширение: в режиме Form — только используемые формой
	# (тот же сбор, что в Borrow-MainAttribute), в режиме All — все ($null)
	$borrowedNames = $null
	if ($mainAttrInfo -and $BorrowMainAttribute -eq 'Form') {
		$borrowedNames = (Collect-FormDataPaths $srcFormXmlPath $srcMainAttrName).FirstLevel
	}
	$linkCtx = Get-LinkContext $srcFormEl $srcMainAttrName ([bool]$mainAttrInfo) $borrowedNames $srcAttrUuids $formAttrIds

	# AutoCommandBar: keep ChildItems (buttons with CommandName→0). Autofill — как в источнике: Конфигуратор
	# копирует значение, а true (умолчание) не пишет (замер М7б, эталон заимствования Конфигуратором)
	$autoCmdXml = ""
	if ($srcAutoCmd) {
		$autoCmdXml = $srcAutoCmd.OuterXml
		$autoCmdXml = [regex]::Replace($autoCmdXml, $nsStripPattern, '')
		$autoCmdXml = [regex]::Replace($autoCmdXml, '<CommandName>[^<]*</CommandName>', '<CommandName>0</CommandName>')
		$autoCmdXml = [regex]::Replace($autoCmdXml, '^(<AutoCommandBar\b[^>]*>)\s*<Autofill>true</Autofill>', '$1')
		# Вложенный CommandSet выбрасывается целиком, а не опустошается: Конфигуратор в заимствованной
		# форме оставляет только корневой (тот идёт свойством формы, здесь его нет).
		$autoCmdXml = [regex]::Replace($autoCmdXml, '(?s)\s*<CommandSet>.*?</CommandSet>', '')
		$autoCmdXml = [regex]::Replace($autoCmdXml, '\s*<CommandSet/>', '')
		# Strip data-binding tags whose root attribute isn't borrowed
		$autoCmdXml = Strip-FormBindings $autoCmdXml $mainAttrName
		$autoCmdXml = Rewrite-ChoiceParameterLinks $autoCmdXml $linkCtx
		$autoCmdXml = [regex]::Replace($autoCmdXml, '^<AutoCommandBar\b([^>]*[^/])>\s*</AutoCommandBar>$', '<AutoCommandBar$1/>')
	}

	# Картинка декорации в заимствованную форму не переносится: Конфигуратор выбрасывает <Picture>
	# у PictureDecoration из обеих частей формы при любом виде картинки (своя, общая, стандартная)
	# и не тянет за ней ни файл, ни общую картинку. Замер 8.3.27: 10 декораций в 5 формах УТ.
	# Картинки кнопок, таблиц и полей картинки остаются — вместе с файлами, см. копирование ниже.
	if ($srcChildItems) {
		foreach ($decoPic in @($srcChildItems.SelectNodes(".//*[local-name()='PictureDecoration']/*[local-name()='Picture']"))) {
			$prevWs = $decoPic.PreviousSibling
			if ($prevWs -and ($prevWs.NodeType -eq 'Whitespace' -or $prevWs.NodeType -eq 'SignificantWhitespace')) {
				$decoPic.ParentNode.RemoveChild($prevWs) | Out-Null
			}
			$decoPic.ParentNode.RemoveChild($decoPic) | Out-Null
		}
	}

	# ChildItems: copy full tree, clean up base-config references
	$childItemsXml = ""
	if ($srcChildItems) {
		$childItemsXml = $srcChildItems.OuterXml
		$childItemsXml = [regex]::Replace($childItemsXml, $nsStripPattern, '')
		# Replace all CommandName values with 0
		$childItemsXml = [regex]::Replace($childItemsXml, '<CommandName>[^<]*</CommandName>', '<CommandName>0</CommandName>')
		# Strip data-binding tags whose root attribute isn't borrowed
		# (DataPath/TitleDataPath/FooterDataPath/HeaderDataPath/MultipleValue*/RowPicture*)
		$childItemsXml = Strip-FormBindings $childItemsXml $mainAttrName
		$childItemsXml = Rewrite-ChoiceParameterLinks $childItemsXml $linkCtx
		# Вложенные CommandSet (у таблиц, полей табличного документа и т.п.) — целиком, см. выше.
		# Исключение — набор таблицы самого основного реквизита, когда он заимствован: его команды
		# (Find/CancelSearch динамического списка) снова разрешимы, и Конфигуратор набор оставляет
		# (эталоны УТ CommonMain/ФайлыВТоме, StdPic_WithMain/ЖурналСкладскихАктов; без основного
		# реквизита и у прочих элементов — выброшен во всех эталонах).
		$keptCmdSets = [ordered]@{}
		if ($mainAttrName) {
			$mainTablePat = '(?s)(<Table name="[^"]+" id="\d+">(?:(?!<ChildItems>|</Table>|<CommandSet>).)*?<DataPath>' +
				[regex]::Escape($mainAttrName) + '</DataPath>(?:(?!<ChildItems>|</Table>|<CommandSet>).)*?)(<CommandSet>.*?</CommandSet>)'
			$childItemsXml = [regex]::Replace($childItemsXml, $mainTablePat, {
				param($m)
				$key = "@@KEPTCMDSET$($keptCmdSets.Count)@@"
				$keptCmdSets[$key] = $m.Groups[2].Value
				$m.Groups[1].Value + $key
			})
		}
		$childItemsXml = [regex]::Replace($childItemsXml, '(?s)\s*<CommandSet>.*?</CommandSet>', '')
		$childItemsXml = [regex]::Replace($childItemsXml, '\s*<CommandSet/>', '')
		foreach ($key in $keptCmdSets.Keys) { $childItemsXml = $childItemsXml.Replace($key, $keptCmdSets[$key]) }
		$childItemsXml = Rewrite-TypeLinks $childItemsXml $linkCtx
		# Strip element-level Events (base form handlers not in extension)
		$childItemsXml = [regex]::Replace($childItemsXml, '(?s)\s*<Events>.*?</Events>', '')

		# Collect CommonPicture references from ChildItems and AutoCommandBar
		$referencedPictures = @{}
		$picRefs = [regex]::Matches($childItemsXml, '<xr:Ref>CommonPicture\.(\w+)</xr:Ref>')
		foreach ($m in $picRefs) { $referencedPictures[$m.Groups[1].Value] = $true }
		if ($autoCmdXml) {
			$picRefs2 = [regex]::Matches($autoCmdXml, '<xr:Ref>CommonPicture\.(\w+)</xr:Ref>')
			foreach ($m in $picRefs2) { $referencedPictures[$m.Groups[1].Value] = $true }
		}

		# Auto-borrow referenced CommonPictures (if not already borrowed)
		$autoBorrowedPics = @()
		$renderPics = @{}
		foreach ($picName in $referencedPictures.Keys) {
			if (-not (Test-ObjectExists "CommonPicture" $picName)) {
				$picSrcFile = Join-Path (Join-Path $cfgDir "CommonPictures") "${picName}.xml"
				if ($RenderOnly) { if (Test-Path $picSrcFile) { $renderPics[$picName] = $true }; continue }
				if (Test-Path $picSrcFile) {
					$src = Read-SourceObject "CommonPicture" $picName
					$borrowedXml = Build-BorrowedObjectXml "CommonPicture" $picName $src.Uuid $src.Properties
					$targetDir = Join-Path $extDir "CommonPictures"
					if (-not (Test-Path $targetDir)) {
						New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
					}
					$targetFile = Join-Path $targetDir "${picName}.xml"
					$encBom = New-Object System.Text.UTF8Encoding($true)
					[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $encBom)
					Add-ToChildObjects "CommonPicture" $picName
					$autoBorrowedPics += $picName
					$script:borrowedFiles += $targetFile
					Info "  Auto-borrowed: CommonPicture.${picName}"
				} else {
					Warn "  CommonPicture.${picName} not found in source config — will strip from form"
				}
			}
		}

		# Collect all borrowed CommonPictures (including previously borrowed)
		$borrowedPicSet = @{}
		$nsMgr2 = New-Object System.Xml.XmlNamespaceManager($script:xmlDoc.NameTable)
		$nsMgr2.AddNamespace("md", $script:mdNs)
		$picNodes = $script:xmlDoc.SelectNodes("//md:ChildObjects/md:CommonPicture", $nsMgr2)
		foreach ($pn in $picNodes) { $borrowedPicSet[$pn.InnerText] = $true }
		foreach ($rp in $renderPics.Keys) { $borrowedPicSet[$rp] = $true }

		# Strip <Picture> blocks referencing non-borrowed CommonPictures
		$picBlockPattern = '(?s)\s*<Picture>\s*<xr:Ref>CommonPicture\.(\w+)</xr:Ref>.*?</Picture>'
		$picMatches = [regex]::Matches($childItemsXml, $picBlockPattern)
		# Process in reverse order to preserve positions
		for ($mi = $picMatches.Count - 1; $mi -ge 0; $mi--) {
			$pm = $picMatches[$mi]
			$cpName = $pm.Groups[1].Value
			if (-not $borrowedPicSet.ContainsKey($cpName)) {
				$childItemsXml = $childItemsXml.Remove($pm.Index, $pm.Length)
			}
		}
		# Стандартные картинки (StdPicture.*) не вырезаются: Конфигуратор оставляет их у кнопок, подменю
		# и страниц в обеих частях формы (эталоны 8.3.27, 26 элементов в 3 формах).

		# Same Picture strip for AutoCommandBar
		if ($autoCmdXml) {
			$acPicMatches = [regex]::Matches($autoCmdXml, $picBlockPattern)
			for ($mi = $acPicMatches.Count - 1; $mi -ge 0; $mi--) {
				$pm = $acPicMatches[$mi]
				$cpName = $pm.Groups[1].Value
				if (-not $borrowedPicSet.ContainsKey($cpName)) {
					$autoCmdXml = $autoCmdXml.Remove($pm.Index, $pm.Length)
				}
			}
		}

		# Auto-borrow Enums + EnumValues referenced via DesignTimeRef in ChoiceParameters
		# Collect Enum -> [EnumValue names] map
		$dtRefs = [regex]::Matches($childItemsXml, 'xr:DesignTimeRef">Enum\.(\w+)\.EnumValue\.(\w+)')
		$referencedEnumValues = @{}
		foreach ($m in $dtRefs) {
			$eName = $m.Groups[1].Value
			$evName = $m.Groups[2].Value
			if (-not $referencedEnumValues.ContainsKey($eName)) { $referencedEnumValues[$eName] = @{} }
			$referencedEnumValues[$eName][$evName] = $true
		}

		foreach ($enumName in $referencedEnumValues.Keys) {
			if (-not $RenderOnly -and -not (Test-ObjectExists "Enum" $enumName)) {
				$enumSrcFile = Join-Path (Join-Path $cfgDir "Enums") "${enumName}.xml"
				if (Test-Path $enumSrcFile) {
					# Read source Enum to get UUID and EnumValue UUIDs
					$srcParser = New-Object System.Xml.XmlDocument
					$srcParser.PreserveWhitespace = $true
					$srcParser.Load($enumSrcFile)
					$srcEnumEl = $null
					foreach ($cn in $srcParser.DocumentElement.ChildNodes) {
						if ($cn.NodeType -eq 'Element') { $srcEnumEl = $cn; break }
					}
					$srcEnumUuid = $srcEnumEl.GetAttribute("uuid")

					# Find source EnumValues by name
					$enumValueXmls = @()
					$neededValues = $referencedEnumValues[$enumName]
					$srcNsMgr = New-Object System.Xml.XmlNamespaceManager($srcParser.NameTable)
					$srcNsMgr.AddNamespace("md", $script:mdNs)
					$srcEvNodes = $srcEnumEl.SelectNodes("md:ChildObjects/md:EnumValue", $srcNsMgr)
					foreach ($evNode in $srcEvNodes) {
						$evUuid = $evNode.GetAttribute("uuid")
						$evNameNode = $evNode.SelectSingleNode("md:Properties/md:Name", $srcNsMgr)
						if ($evNameNode -and $neededValues.ContainsKey($evNameNode.InnerText)) {
							$newEvUuid = [guid]::NewGuid().ToString()
							$enumValueXmls += @"
			<EnumValue uuid="${newEvUuid}">
				<InternalInfo/>
				<Properties>
					<ObjectBelonging>Adopted</ObjectBelonging>
					<Name>$($evNameNode.InnerText)</Name>
					<Comment/>
					<ExtendedConfigurationObject>${evUuid}</ExtendedConfigurationObject>
				</Properties>
			</EnumValue>
"@
						}
					}

					# Build borrowed Enum with EnumValues in ChildObjects
					$src = Read-SourceObject "Enum" $enumName
					$borrowedXml = Build-BorrowedObjectXml "Enum" $enumName $src.Uuid $src.Properties
					if ($enumValueXmls.Count -gt 0) {
						$evBlock = ($enumValueXmls -join "`r`n")
						$borrowedXml = $borrowedXml -replace '<ChildObjects/>', "<ChildObjects>`r`n${evBlock}`r`n`t`t</ChildObjects>"
					}

					$targetDir = Join-Path $extDir "Enums"
					if (-not (Test-Path $targetDir)) {
						New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
					}
					$targetFile = Join-Path $targetDir "${enumName}.xml"
					$encBom = New-Object System.Text.UTF8Encoding($true)
					[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $encBom)
					Add-ToChildObjects "Enum" $enumName
					$script:borrowedFiles += $targetFile
					Info "  Auto-borrowed: Enum.${enumName} (with $($enumValueXmls.Count) EnumValue(s))"
				} else {
					Warn "  Enum.${enumName} not found in source config"
				}
			}
		}
	}

	# Вне блока ChildItems: стили нужны и оформлению формы без элементов
	# Auto-borrow StyleItems referenced in ChildItems and in the form's conditional appearance
	# (стиль только из оформления Конфигуратор тоже заимствует — эталон УТ CAStyle)
	# Pattern 1: <Font ref="style:XXX" kind="StyleItem"/>, <TitleFont ref="style:XXX" ... kind="StyleItem"/>
	# Pattern 2: <BackColor>style:XXX</BackColor>, <TextColor>style:XXX</TextColor>, etc.
	# Порядок первого упоминания — как в Python-порте (от него зависит порядок в ChildObjects)
	$styleScanXml = $childItemsXml + $srcCondAppearanceXml
	$referencedStyles = [ordered]@{}
	$styleRefs1 = [regex]::Matches($styleScanXml, 'ref="style:(\w+)"[^>]*kind="StyleItem"')
	foreach ($m in $styleRefs1) { $referencedStyles[$m.Groups[1].Value] = $true }
	# Закрывающий тег может быть с префиксом: в оформлении значение — <dcscor:value>style:X</dcscor:value>
	$styleRefs2 = [regex]::Matches($styleScanXml, '>style:(\w+)</[\w:]+>')
	foreach ($m in $styleRefs2) { $referencedStyles[$m.Groups[1].Value] = $true }

	foreach ($styleName in $referencedStyles.Keys) {
		if (-not $RenderOnly -and -not (Test-ObjectExists "StyleItem" $styleName)) {
			$styleSrcFile = Join-Path (Join-Path $cfgDir "StyleItems") "${styleName}.xml"
			if (Test-Path $styleSrcFile) {
				$src = Read-SourceObject "StyleItem" $styleName
				$borrowedXml = Build-BorrowedObjectXml "StyleItem" $styleName $src.Uuid $src.Properties
				$targetDir = Join-Path $extDir "StyleItems"
				if (-not (Test-Path $targetDir)) {
					New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
				}
				$targetFile = Join-Path $targetDir "${styleName}.xml"
				$encBom = New-Object System.Text.UTF8Encoding($true)
				[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $encBom)
				Add-ToChildObjects "StyleItem" $styleName
				$script:borrowedFiles += $targetFile
				Info "  Auto-borrowed: StyleItem.${styleName}"
			}
			# Файла нет — встроенный стиль платформы (ImportantColor, AccentColor…): заимствовать
			# нечего, пропускаем молча. Пользовательский стиль, на который ссылается форма, в
			# валидном источнике существует всегда — предупреждение было только шумом.
		}
	}
	# Открывающий тег <Form ...> берём из исходной формы — ради её объявлений пространств имён,
	# но version подставляем СВОЮ: форма обязана нести версию расширения, иначе платформа
	# отвергает импорт (форма 2.13 внутри расширения 2.17). Раньше тег копировался целиком,
	# и версия источника молча побеждала.
	$xmlDecl = '<?xml version="1.0" encoding="UTF-8"?>'
	$formTag = "<Form version=`"${formVersion}`">"
	if ($srcFormContent -match '(?s)^(<\?xml[^?]*\?>)') { $xmlDecl = $Matches[1] }
	if ($srcFormContent -match '(<Form[^>]*>)') {
		$srcTag = $Matches[1]
		$srcNs = $srcTag -replace '^<Form\s*', '' -replace '\s*/?>$', '' -replace '\s*version="[^"]*"', ''
		# 2.21 (8.5): пространство палитры. Место строгое — после lf, перед style.
		if ((Get-FormatRank $formVersion) -ge 221 -and $srcNs -notmatch 'xmlns:pal=') {
			$srcNs = $srcNs -replace ' xmlns:style=', ' xmlns:pal="http://v8.1c.ru/8.1/data/ui/colors/palette" xmlns:style='
		}
		$formTag = if ($srcNs) { "<Form $srcNs version=`"${formVersion}`">" } else { "<Form version=`"${formVersion}`">" }
	}

	# Build output Form.xml
	$formXmlSb = New-Object System.Text.StringBuilder
	$formXmlSb.Append($xmlDecl) | Out-Null
	$formXmlSb.Append("`r`n") | Out-Null
	$formXmlSb.Append($formTag) | Out-Null
	$formXmlSb.Append("`r`n") | Out-Null

	# Part 1: form properties + AutoCommandBar + ChildItems
	foreach ($propXml in $formProps) {
		$propXml = [regex]::Replace($propXml, $nsStripPattern, '')
		$formXmlSb.Append("`t$propXml`r`n") | Out-Null
	}
	if ($autoCmdXml) {
		$formXmlSb.Append("`t$autoCmdXml") | Out-Null
		$formXmlSb.Append("`r`n") | Out-Null
	}
	if ($childItemsXml) {
		$formXmlSb.Append("`t$childItemsXml") | Out-Null
		$formXmlSb.Append("`r`n") | Out-Null
	}
	# Attributes: основной реквизит (с -BorrowMainAttribute) и условное оформление формы — после него
	$withMainAttr = $BorrowMainAttr -and $mainAttrInfo
	if ($withMainAttr -or $srcCondAppearanceXml) {
		$formXmlSb.Append("`t<Attributes>`r`n") | Out-Null
		if ($withMainAttr) { $formXmlSb.Append("`t`t$($mainAttrInfo.Xml)`r`n") | Out-Null }
		if ($srcCondAppearanceXml) { $formXmlSb.Append("`t`t$srcCondAppearanceXml`r`n") | Out-Null }
		$formXmlSb.Append("`t</Attributes>") | Out-Null
	} else {
		$formXmlSb.Append("`t<Attributes/>") | Out-Null
	}
	$formXmlSb.Append("`r`n") | Out-Null

	# BaseForm: same content, indented one more level (многострочный текст не сдвигается)
	$formXmlSb.Append("`t<BaseForm version=`"${formVersion}`">") | Out-Null
	$formXmlSb.Append("`r`n") | Out-Null

	foreach ($propXml in $formProps) {
		$propXml = [regex]::Replace($propXml, $nsStripPattern, '')
		$formXmlSb.Append((Get-BaseFormIndented $propXml "`t`t") + "`r`n") | Out-Null
	}
	if ($autoCmdXml) {
		$formXmlSb.Append((Get-BaseFormIndented $autoCmdXml "`t`t") + "`r`n") | Out-Null
	}
	if ($childItemsXml) {
		$formXmlSb.Append((Get-BaseFormIndented $childItemsXml "`t`t") + "`r`n") | Out-Null
	}

	# BaseForm Attributes: same as main section
	if ($withMainAttr -or $srcCondAppearanceXml) {
		$formXmlSb.Append("`t`t<Attributes>`r`n") | Out-Null
		# В BaseForm та же секция на уровень глубже — сдвиг тот же, что у ChildItems
		if ($withMainAttr) { $formXmlSb.Append((Get-BaseFormIndented $mainAttrInfo.Xml "`t`t`t") + "`r`n") | Out-Null }
		if ($srcCondAppearanceXml) { $formXmlSb.Append((Get-BaseFormIndented $srcCondAppearanceXml "`t`t`t") + "`r`n") | Out-Null }
		$formXmlSb.Append("`t`t</Attributes>") | Out-Null
	} else {
		$formXmlSb.Append("`t`t<Attributes/>") | Out-Null
	}
	$formXmlSb.Append("`r`n") | Out-Null
	$formXmlSb.Append("`t</BaseForm>") | Out-Null
	$formXmlSb.Append("`r`n") | Out-Null
	$formXmlSb.Append("</Form>") | Out-Null

	# Динамический список: оболочка его основной таблицы и тильда у путей полей — в конце запуска
	# (шаги 14a и 14c), по итоговому составу расширения — реквизиты основной таблицы заимствует
	# Borrow-MainAttribute уже после формы, а в пакете — и соседние формы.
	$formXmlText = $formXmlSb.ToString()
	$pendingDynList = ($withMainAttr -and ($mainAttrInfo.Xml -match ':DynamicList<' -or $mainAttrInfo.Xml -match 'xsi:type="DynamicList"'))
	# Write Form.xml
	$formXmlDir = Join-Path $extFormDir "Ext"
	if (-not $RenderOnly -and -not (Test-Path $formXmlDir)) {
		New-Item -ItemType Directory -Path $formXmlDir -Force | Out-Null
	}
	$formXmlFile = Join-Path $formXmlDir "Form.xml"
	# Пустой элемент: XmlWriter отдаёт `<a />`, Конфигуратор пишет `<a/>`. Внутри
	# CDATA/комментария ` />` может быть содержимым (там `>` не экранируется),
	# поэтому они идут первыми ветками альтернации и возвращаются как есть.
	# Здесь источник не XmlWriter, а OuterXml исходного документа — спацовывает так же.
	$formXmlText = [regex]::Replace($formXmlText, '(?s)<!\[CDATA\[.*?\]\]>|<!--.*?-->|(?<=\S) />', { param($m) if ($m.Value -eq ' />') { '/>' } else { $m.Value } })
	# Файл создаём мы — канон выгрузки: CRLF в разделителях строк.
	$formXmlText = ($formXmlText -replace "`r`n", "`n") -replace "`n", "`r`n"
	if ($RenderOnly) {
		$script:droppedLinks = @()
		return $formXmlText
	}
	[System.IO.File]::WriteAllText($formXmlFile, $formXmlText, $enc)
	if ($pendingDynList) {
		$dlMt = [regex]::Match($mainAttrInfo.Xml, '<MainTable>([^<]*)</MainTable>')
		$dlQt = [regex]::Match($mainAttrInfo.Xml, '(?s)<QueryText>(.*?)</QueryText>')
		$script:dynListForms += @{
			File = $formXmlFile; MainName = $mainAttrInfo.Name
			Manual = ($mainAttrInfo.Xml -match '<ManualQuery>true</ManualQuery>')
			MainTable = $(if ($dlMt.Success) { $dlMt.Groups[1].Value.Trim() } else { '' })
			Query = $(if ($dlQt.Success) { [System.Net.WebUtility]::HtmlDecode($dlQt.Groups[1].Value) } else { '' })
		}
	}
	Info "  Created: $formXmlFile"
	if ($script:droppedLinks.Count -gt 0) {
		$uniq = @($script:droppedLinks | Sort-Object -Unique)
		Warn "  Вырезано связей формы: $($uniq.Count) — путь не разрешается в расширении: $($uniq -join ', ')"
		$script:droppedLinks = @()
	}

	# 6. Create empty Module.bsl — but NEVER overwrite an existing one (re-borrow must
	# not clobber user code added to the form module).
	$moduleDir = Join-Path $formXmlDir "Form"
	if (-not (Test-Path $moduleDir)) {
		New-Item -ItemType Directory -Path $moduleDir -Force | Out-Null
	}
	$moduleBslFile = Join-Path $moduleDir "Module.bsl"
	if (Test-Path $moduleBslFile) {
		Info "  Preserved existing Module.bsl"
	} else {
		[System.IO.File]::WriteAllText($moduleBslFile, "", $enc)
		Info "  Created: $moduleBslFile"
	}

	# 6b. Встроенные картинки элементов. Form.xml ссылается на них как <xr:Abs>Файл</xr:Abs>, а сам файл
	# лежит в Ext/Form/Items/<Элемент>/<Файл>; без него платформа отвергает расширение («Файл не найден»).
	# Конфигуратор копирует их байт в байт. Берём ровно то, на что ссылается скелет (картинки декораций
	# выброшены выше). Уже лежащий файл не перезаписываем: его могли заменить в расширении.
	$picFiles = @()
	$srcItemsDir = Join-Path (Join-Path (Split-Path $srcFormXmlPath -Parent) "Form") "Items"
	$picRels = New-Object System.Collections.Generic.List[string]
	foreach ($sect in @($srcAutoCmd, $srcChildItems)) {
		if (-not $sect) { continue }
		foreach ($absNode in @($sect.SelectNodes(".//*[local-name()='Abs' and namespace-uri()='http://v8.1c.ru/8.3/xcf/readable']"))) {
			$picOwner = $absNode.ParentNode.ParentNode
			$picElName = $picOwner.GetAttribute("name")
			$picFileName = $absNode.InnerText.Trim()
			if (-not $picElName -or -not $picFileName) { continue }
			# Платформа пишет сюда голое имя файла. Иное (путь, «..») — не наша выгрузка: мимо Items не ходим.
			if ($picElName -match '[\\/]' -or $picFileName -match '[\\/]' -or
				$picElName -match '^\.\.?$' -or $picFileName -match '^\.\.?$') {
				Warn "  Картинка элемента пропущена — не имя файла: $picElName / $picFileName"
				continue
			}
			$rel = "$picElName/$picFileName"
			if (-not $picRels.Contains($rel)) { $picRels.Add($rel) }
		}
	}
	$picRelArr = $picRels.ToArray()
	[Array]::Sort($picRelArr, [System.StringComparer]::Ordinal)
	foreach ($rel in $picRelArr) {
		$picParts = $rel.Split('/')
		$srcPic = Join-Path (Join-Path $srcItemsDir $picParts[0]) $picParts[1]
		$dstPicDir = Join-Path (Join-Path $moduleDir "Items") $picParts[0]
		$dstPic = Join-Path $dstPicDir $picParts[1]
		if (Test-Path -LiteralPath $dstPic) {
			Info "  Preserved existing: $dstPic"
			continue
		}
		if (-not (Test-Path -LiteralPath $srcPic -PathType Leaf)) {
			Warn "  Картинка элемента не найдена в источнике: $srcPic"
			continue
		}
		if (-not (Test-Path -LiteralPath $dstPicDir)) { New-Item -ItemType Directory -Path $dstPicDir -Force | Out-Null }
		Copy-Item -LiteralPath $srcPic -Destination $dstPic
		$picFiles += $dstPic
		Info "  Copied: $dstPic"
	}

	# 7. Register form: общая форма — в Configuration.xml, форма объекта — в ChildObjects владельца
	if ($isCommonForm) {
		if (-not $commonFormRegistered) { Add-ToChildObjects $typeName $objName }
	} else {
		if (-not $Rebuild) { Register-FormInObject $typeName $objName $formName }
	}

	return @($formMetaFile, $formXmlFile, $moduleBslFile) + $picFiles
}

# --- 10d. Helper: register form in parent object's ChildObjects ---
function Register-FormInObject {
	param([string]$typeName, [string]$objName, [string]$formName)

	$dirName = $childTypeDirMap[$typeName]
	$objFile = Join-Path (Join-Path $extDir $dirName) "${objName}.xml"

	if (-not (Test-Path $objFile)) {
		Warn "Parent object file not found: $objFile — form not registered in ChildObjects"
		return
	}

	$objDoc = New-Object System.Xml.XmlDocument
	$objDoc.PreserveWhitespace = $true
	$objDoc.Load($objFile)

	$objNs = New-Object System.Xml.XmlNamespaceManager($objDoc.NameTable)
	$objNs.AddNamespace("md", "http://v8.1c.ru/8.3/MDClasses")

	# Find the type element
	$objEl = $null
	foreach ($c in $objDoc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $objEl = $c; break }
	}
	if (-not $objEl) {
		Warn "No type element in $objFile — form not registered"
		return
	}

	# Find or create ChildObjects
	$childObjs = $objEl.SelectSingleNode("md:ChildObjects", $objNs)
	if (-not $childObjs) {
		# Create ChildObjects element
		$childObjs = $objDoc.CreateElement("ChildObjects", "http://v8.1c.ru/8.3/MDClasses")
		$objEl.AppendChild($objDoc.CreateWhitespace("`r`n`t`t")) | Out-Null
		$objEl.AppendChild($childObjs) | Out-Null
		$objEl.AppendChild($objDoc.CreateWhitespace("`r`n`t")) | Out-Null
	}

	# Check dedup
	foreach ($c in $childObjs.ChildNodes) {
		if ($c.NodeType -eq 'Element' -and $c.LocalName -eq "Form" -and $c.InnerText -eq $formName) {
			Warn "Form '$formName' already in ChildObjects of ${typeName}.${objName}"
			return
		}
	}

	# Expand self-closing if needed
	if (-not $childObjs.HasChildNodes -or $childObjs.IsEmpty) {
		$closeWs = $objDoc.CreateWhitespace("`r`n`t`t")
		$childObjs.AppendChild($closeWs) | Out-Null
	}

	# Add <Form>formName</Form>
	$formEl = $objDoc.CreateElement("Form", "http://v8.1c.ru/8.3/MDClasses")
	$formEl.InnerText = $formName

	$trailing = $childObjs.LastChild
	$ws = $objDoc.CreateWhitespace("`r`n`t`t`t")
	# Место — по канону вида (у документа форма до ТЧ, у справочника после)
	$anchor = Find-ChildAnchor $childObjs "Form" $objEl.LocalName
	if ($anchor) {
		$childObjs.InsertBefore($formEl, $anchor) | Out-Null
		$childObjs.InsertBefore($ws, $anchor) | Out-Null
	} elseif ($trailing -and ($trailing.NodeType -eq 'Whitespace' -or $trailing.NodeType -eq 'SignificantWhitespace')) {
		$childObjs.InsertBefore($ws, $trailing) | Out-Null
		$childObjs.InsertBefore($formEl, $trailing) | Out-Null
	} else {
		$childObjs.AppendChild($ws) | Out-Null
		$childObjs.AppendChild($formEl) | Out-Null
	}

	# Save object XML
	# Стиль исходника снимаем ДО записи: правка чужого файла наследует его BOM/EOL/заголовок
	# (#44/#46/#47), новый файл получает канон выгрузки. Зеркало _detect_xml_style в py-порту.
	$style2 = Detect-XmlStyle $objFile
	$settings2 = New-Object System.Xml.XmlWriterSettings
	$settings2.Encoding = New-Object System.Text.UTF8Encoding($true)
	$settings2.Indent = $false
	$settings2.NewLineHandling = [System.Xml.NewLineHandling]::None
	$memStream2 = New-Object System.IO.MemoryStream
	$writer2 = [System.Xml.XmlWriter]::Create($memStream2, $settings2)
	$objDoc.Save($writer2)
	$writer2.Flush(); $writer2.Close()
	$text2 = [System.Text.Encoding]::UTF8.GetString($memStream2.ToArray())
	$memStream2.Close()
	$text2 = Finalize-XmlText $text2 $style2
	$writeBom2 = ($null -eq $style2) -or $style2.bom
	[System.IO.File]::WriteAllText($objFile, $text2, (New-Object System.Text.UTF8Encoding($writeBom2)))
	Info "  Registered form in: $objFile"
}

# --- 10e. Helpers: объект в расширении и вид принадлежности (Adopted/Native) ---
# Файл объекта любого вида (собственного или заимствованного) уже есть в расширении.
function Test-ObjectExists {
	param([string]$typeName, [string]$objName)

	$dirName = $childTypeDirMap[$typeName]
	$objFile = Join-Path (Join-Path $extDir $dirName) "${objName}.xml"
	return (Test-Path $objFile)
}

# Метаданные файла принадлежат заимствованному (Adopted) объекту, а не собственному.
function Test-XmlFileAdopted([string]$xmlFile) {
	if (-not (Test-Path -LiteralPath $xmlFile)) { return $false }
	try {
		$doc = New-Object System.Xml.XmlDocument
		$doc.PreserveWhitespace = $false
		$doc.Load($xmlFile)
		if (-not $doc.DocumentElement) { return $false }
		$el = $null
		foreach ($ch in $doc.DocumentElement.ChildNodes) {
			if ($ch.NodeType -eq 'Element') { $el = $ch; break }
		}
		if (-not $el) { return $false }
		$props = $el.SelectSingleNode("*[local-name()='Properties']")
		if (-not $props) { return $false }
		$belonging = $props.SelectSingleNode("*[local-name()='ObjectBelonging']")
		return [bool]($belonging -and $belonging.InnerText.Trim() -ceq 'Adopted')
	} catch {
		return $false
	}
}

# Объект расширения заимствован из основной конфигурации (ObjectBelonging=Adopted).
function Test-ObjectAdopted {
	param([string]$typeName, [string]$objName)

	if (-not $childTypeDirMap.ContainsKey($typeName)) { return $false }
	$objFile = Join-Path (Join-Path $extDir $childTypeDirMap[$typeName]) "${objName}.xml"
	return (Test-XmlFileAdopted $objFile)
}

# Явный запрос упёрся в собственный объект расширения: заимствовать его как свой нельзя.
function Fail-OwnObjectConflict([string]$label) {
	[Console]::Error.WriteLine("Extension object exists but is not borrowed (not Adopted): $label — resolve the name conflict (e.g. add the extension prefix to the own object). Extension not changed")
	exit 1
}

# --- 10f. Helper: пометка расширенного свойства (<xr:PropertyState>) ---
# Свойство появилось в формате 2.19 (8.3.26): на 2.18 и ниже платформа молча выбрасывает элемент
# при загрузке. С 2.19 Конфигуратор ставит его сам при выгрузке — эмитим, чтобы исходники навыка
# совпадали с эталоном. Имя свойства = базовое имя файла модуля (Module / ObjectModule / …),
# у заимствованной формы — Form. Ставит тот, кто создал файл модуля (или форму).
function Build-PropertyStateXml {
	param([string]$propertyName, [string]$indent, [string]$nl = "`n")

	# EOL файла, а не Environment.NewLine: блок вставляется в готовый CRLF-файл, и на другой ОС
	# AppendLine дал бы смешанные переводы строк.
	$lines = @(
		"${indent}<xr:PropertyState>",
		"${indent}`t<xr:Property>${propertyName}</xr:Property>",
		"${indent}`t<xr:State>Extended</xr:State>",
		"${indent}</xr:PropertyState>"
	)
	return ($lines -join $nl)
}

function Set-PropertyStateFlag {
	param([string]$objFile, [string]$propertyName, [string]$formatVersion)

	if ((Get-FormatRank $formatVersion) -lt 219) { return }
	if (-not (Test-Path $objFile)) { return }

	$enc = New-Object System.Text.UTF8Encoding($true)
	$text = [System.IO.File]::ReadAllText($objFile, $enc)
	$nl = if ($text -match "`r`n") { "`r`n" } else { "`n" }

	# ПЕРВЫЙ <InternalInfo> в файле — собственный у объекта: у реквизитов и подобъектов свои,
	# но они лежат ниже, внутри <ChildObjects>.
	$empty = [regex]::Match($text, '([ \t]*)<InternalInfo\s*/>')
	$open = [regex]::Match($text, '(?s)([ \t]*)<InternalInfo>(.*?)</InternalInfo>')

	if ($empty.Success -and (-not $open.Success -or $empty.Index -lt $open.Index)) {
		$ind = $empty.Groups[1].Value
		$block = Build-PropertyStateXml $propertyName ($ind + "`t") $nl
		$replacement = "${ind}<InternalInfo>${nl}${block}${nl}${ind}</InternalInfo>"
		$text = $text.Remove($empty.Index, $empty.Length).Insert($empty.Index, $replacement)
	} elseif ($open.Success) {
		if ($open.Groups[2].Value -match "<xr:Property>$([regex]::Escape($propertyName))</xr:Property>") { return }
		$ind = $open.Groups[1].Value
		$block = Build-PropertyStateXml $propertyName ($ind + "`t") $nl
		# Дописываем в КОНЕЦ InternalInfo: у Конфигуратора PropertyState идёт после GeneratedType.
		$closeAt = $open.Index + $open.Length - "</InternalInfo>".Length - $ind.Length
		$text = $text.Insert($closeAt, "${block}${nl}")
	} else {
		return
	}

	[System.IO.File]::WriteAllText($objFile, $text, $enc)
}

# --- 10g. Helper: пустой модуль заимствованного объекта ---
function New-BorrowedModuleFile {
	param([string]$typeName, [string]$objName, [string]$moduleKind)

	$dirName = $childTypeDirMap[$typeName]
	$objDir = Join-Path (Join-Path $extDir $dirName) $objName
	$moduleDir = Join-Path $objDir "Ext"
	if (-not (Test-Path $moduleDir)) { New-Item -ItemType Directory -Path $moduleDir -Force | Out-Null }

	# NEVER overwrite an existing one: повторное заимствование не должно затирать дописанный код
	# (то же правило, что у модуля формы).
	$moduleFile = Join-Path $moduleDir "${moduleKind}.bsl"
	if (Test-Path $moduleFile) {
		Info "  Preserved existing ${moduleKind}.bsl"
	} else {
		$enc = New-Object System.Text.UTF8Encoding($true)
		[System.IO.File]::WriteAllText($moduleFile, "", $enc)
		Info "  Created: $moduleFile"
	}

	# Флаг ставим и для уже существовавшего файла: состояние объекта должно отражать факт модуля.
	Set-PropertyStateFlag (Join-Path (Join-Path $extDir $dirName) "${objName}.xml") $moduleKind $script:formatVersion
	return $moduleFile
}

# --- 11. Helper: generate InternalInfo XML ---
function Build-InternalInfoXml {
	param([string]$typeName, [string]$objName, [string]$indent)

	$types = $script:generatedTypes[$typeName]
	if (-not $types -or $types.Count -eq 0) {
		return "${indent}<InternalInfo/>"
	}

	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("${indent}<InternalInfo>") | Out-Null

	# ExchangePlan: ThisNode UUID before GeneratedTypes
	if ($typeName -eq "ExchangePlan") {
		$thisNodeUuid = [guid]::NewGuid().ToString()
		$sb.AppendLine("${indent}`t<xr:ThisNode>${thisNodeUuid}</xr:ThisNode>") | Out-Null
	}

	foreach ($gt in $types) {
		$fullName = "$($gt.prefix).${objName}"
		$typeId = [guid]::NewGuid().ToString()
		$valueId = [guid]::NewGuid().ToString()
		$sb.AppendLine("${indent}`t<xr:GeneratedType name=`"${fullName}`" category=`"$($gt.category)`">") | Out-Null
		$sb.AppendLine("${indent}`t`t<xr:TypeId>${typeId}</xr:TypeId>") | Out-Null
		$sb.AppendLine("${indent}`t`t<xr:ValueId>${valueId}</xr:ValueId>") | Out-Null
		$sb.AppendLine("${indent}`t</xr:GeneratedType>") | Out-Null
	}

	$sb.Append("${indent}</InternalInfo>") | Out-Null
	return $sb.ToString()
}

# --- 11b. Collect DataPath references from source Form.xml ---
# --- 11b1. Основной реквизит исходной формы ---
# Переносится ЦЕЛИКОМ, а не собирается из констант: имя, тип и состав детей зависят от вида формы.
# У формы объекта это «Объект»/<Тип>Object + SavedData/UseAlways/Columns, у формы списка —
# «Список»/DynamicList + Settings, у формы записи регистра — «Запись»/RecordManager + SavedData.
# Синтез фиксированного набора давал для необъектных форм «Исключение XDTO» при загрузке.
# Конфигуратор меняет у скопированного реквизита только id (эталоны Issue64UtB, Issue66Example2).
# Имена реквизитов ИСХОДНОЙ формы → их id. Ссылки параметров выбора адресуют реквизит формы
# именно по id базовой формы (см. Rewrite-ChoiceParameterLinks).
function Get-FormAttributeIds {
	param($formEl)

	$result = @{}
	$attrs = $formEl.SelectSingleNode("*[local-name()='Attributes']")
	if (-not $attrs) { return $result }
	foreach ($a in $attrs.ChildNodes) {
		if ($a.NodeType -ne 'Element' -or $a.LocalName -ne 'Attribute') { continue }
		$nm = $a.GetAttribute("name"); $id = $a.GetAttribute("id")
		if ($nm -and $id) { $result[$nm] = $id }
	}
	return $result
}

# Контекст разрешения путей в связях формы (см. Resolve-LinkDataPath) — всё по ИСХОДНОЙ форме:
# колонки реквизитов формы, колонки AdditionalColumns, элементы-таблицы и вид основного реквизита.
function Get-LinkContext {
	param($formEl, [string]$mainName, [bool]$mainBorrowed, $borrowedNames, $attrUuids, $formAttrIds)

	$cols = @{}; $addCols = @{}; $tables = @{}; $kind = $null
	$attrs = $formEl.SelectSingleNode("*[local-name()='Attributes']")
	if ($attrs) {
		foreach ($a in $attrs.ChildNodes) {
			if ($a.NodeType -ne 'Element' -or $a.LocalName -ne 'Attribute') { continue }
			$nm = $a.GetAttribute("name")
			$columns = $a.SelectSingleNode("*[local-name()='Columns']")
			if ($columns) {
				foreach ($c in $columns.ChildNodes) {
					if ($c.NodeType -ne 'Element') { continue }
					if ($c.LocalName -eq 'Column') {
						$cols["$nm.$($c.GetAttribute('name'))"] = $c.GetAttribute('id')
					} elseif ($c.LocalName -eq 'AdditionalColumns') {
						$tblPath = $c.GetAttribute('table')
						foreach ($ac in @($c.SelectNodes("*[local-name()='Column']"))) {
							$addCols["$tblPath.$($ac.GetAttribute('name'))"] = $ac.GetAttribute('id')
						}
					}
				}
			}
			if ($mainName -and $nm -ceq $mainName) {
				$typeNode = $a.SelectSingleNode("*[local-name()='Type']/*[local-name()='Type']")
				if ($typeNode) {
					# Тип без имени объекта (cfg:ConstantsSet) — тоже вид
					$tm = [regex]::Match($typeNode.InnerText.Trim(), '^(?:\w+:)?(\w+)(?:\.|$)')
					if ($tm.Success -and $script:mainAttrKinds.ContainsKey($tm.Groups[1].Value)) { $kind = $script:mainAttrKinds[$tm.Groups[1].Value] }
				}
			}
		}
	}
	$items = $formEl.SelectSingleNode("*[local-name()='ChildItems']")
	if ($items) {
		foreach ($t in @($items.SelectNodes(".//*[local-name()='Table']"))) {
			$dp = $t.SelectSingleNode("*[local-name()='DataPath']")
			if ($dp) { $tables[$t.GetAttribute('name')] = @{ Id = $t.GetAttribute('id'); Path = $dp.InnerText.Trim() } }
		}
	}
	$mainId = if ($mainName -and $formAttrIds.ContainsKey($mainName)) { $formAttrIds[$mainName] } else { "1" }
	return @{
		MainName = $mainName; MainId = $mainId; MainBorrowed = $mainBorrowed; MainKind = $kind; BorrowedNames = $borrowedNames
		AttrUuids = $attrUuids; FormAttrIds = $formAttrIds; FormAttrCols = $cols; AddCols = $addCols; Tables = $tables
	}
}

# Ключ сравнения имён в тексте запроса: язык запросов регистронезависим, Ё и Е — одна буква.
function Get-QueryKey([string]$s) {
	return $s.ToUpperInvariant().Replace([string][char]0x0401, [string][char]0x0415)
}

# Виды таблиц языка запросов (рус. и англ.) → вид метаданных. Ключи — через Get-QueryKey.
$script:queryTableKinds = @{}
foreach ($qk in @(
	@("Справочник","Catalog"), @("Документ","Document"), @("Перечисление","Enum"),
	@("ПланВидовХарактеристик","ChartOfCharacteristicTypes"), @("ПланСчетов","ChartOfAccounts"),
	@("ПланВидовРасчета","ChartOfCalculationTypes"), @("ПланОбмена","ExchangePlan"),
	@("БизнесПроцесс","BusinessProcess"), @("Задача","Task"),
	@("РегистрСведений","InformationRegister"), @("РегистрНакопления","AccumulationRegister"),
	@("РегистрБухгалтерии","AccountingRegister"), @("РегистрРасчета","CalculationRegister"),
	@("ЖурналДокументов","DocumentJournal"), @("Константа","Constant"),
	@("Последовательность","Sequence"), @("КритерийОтбора","FilterCriterion"),
	@("ВнешнийИсточникДанных","ExternalDataSource"))) {
	$script:queryTableKinds[(Get-QueryKey $qk[0])] = $qk[1]
	$script:queryTableKinds[(Get-QueryKey $qk[1])] = $qk[1]
}

# Ключевые слова языка запросов, которые могут стоять сразу за таблицей вместо псевдонима.
$script:queryAliasStopWords = @{}
foreach ($kw in @("ГДЕ","WHERE","ЛЕВОЕ","LEFT","ПРАВОЕ","RIGHT","ПОЛНОЕ","FULL","ВНУТРЕННЕЕ","INNER",
	"ВНЕШНЕЕ","OUTER","СОЕДИНЕНИЕ","JOIN","ПО","ON","СГРУППИРОВАТЬ","GROUP","УПОРЯДОЧИТЬ","ORDER",
	"ИМЕЮЩИЕ","HAVING","ОБЪЕДИНИТЬ","UNION","ДЛЯ","FOR","ИТОГИ","TOTALS","ИНДЕКСИРОВАТЬ","INDEX",
	"ИЗ","FROM","ВЫБРАТЬ","SELECT","И","AND","ИЛИ","OR","НЕ","NOT","КОГДА","WHEN","ТОГДА","THEN",
	"ИНАЧЕ","ELSE","КОНЕЦ","END","ПОМЕСТИТЬ","INTO","ССЫЛКА","REFS","В","IN","МЕЖДУ","BETWEEN",
	"ПОДОБНО","LIKE","ЕСТЬ","IS","ИЕРАРХИИ","HIERARCHY","ВОЗР","ASC","УБЫВ","DESC","АВТОУПОРЯДОЧИВАНИЕ",
	"AUTOORDER","ИЗМЕНЕНИЯ","UPDATE","ВСЕ","ALL")) { $script:queryAliasStopWords[(Get-QueryKey $kw)] = $true }

# Стандартные поля по видам объектов (рус. и англ.) — есть у таблицы без заимствования реквизитов.
# У каждого вида свои: Номер/Дата — стандартные у документа, а у справочника это обычные реквизиты,
# которых в оболочке нет. Неизвестный вид — только общие поля. Поля, которые включаются свойством
# объекта (Родитель, Владелец, Период регистра сведений…), — в $script:queryGatedStd. Ключи — Get-QueryKey.
$script:queryStdByKind = @{}
$qsCommon = @("Ссылка","Ref","ПометкаУдаления","DeletionMark","Предопределенный","Predefined",
	"ИмяПредопределенныхДанных","PredefinedDataName","ВерсияДанных","DataVersion","Представление",
	"Presentation","DefaultPicture")
$qsByKind = @{
	"Catalog" = @("Код","Code","Наименование","Description")
	"Document" = @("Номер","Number","Дата","Date","Проведен","Posted","МоментВремени","PointInTime")
	"ChartOfCharacteristicTypes" = @("Код","Code","Наименование","Description","ТипЗначения","ValueType")
	"ChartOfAccounts" = @("Код","Code","Наименование","Description","Родитель","Parent","Порядок","Order","Вид","Type","Забалансовый","OffBalance")
	"ChartOfCalculationTypes" = @("Код","Code","Наименование","Description")
	"ExchangePlan" = @("Код","Code","Наименование","Description","НомерОтправленного","SentNo","НомерПринятого","ReceivedNo","ЭтотУзел","ThisNode")
	"BusinessProcess" = @("Номер","Number","Дата","Date","Завершен","Completed","Стартован","Started","ВедущаяЗадача","HeadTask")
	"Task" = @("Номер","Number","Дата","Date","Наименование","Description","Выполнена","Executed","БизнесПроцесс","BusinessProcess","ТочкаМаршрута","RoutePoint")
	"Enum" = @("Порядок","Order")
	"DocumentJournal" = @("Номер","Number","Дата","Date","Проведен","Posted","Тип","Type")
	"InformationRegister" = @()
	"AccumulationRegister" = @("Период","Period","Регистратор","Recorder","НомерСтроки","LineNumber","Активность","Active","ВидДвижения","RecordType")
	"AccountingRegister" = @("Период","Period","Регистратор","Recorder","НомерСтроки","LineNumber","Активность","Active")
	"CalculationRegister" = @("Регистратор","Recorder","НомерСтроки","LineNumber","Активность","Active")
}
$script:queryStdCommon = @{}
foreach ($sf in $qsCommon) { $script:queryStdCommon[(Get-QueryKey $sf)] = $true }
foreach ($qsk in $qsByKind.Keys) {
	$set = @{}
	foreach ($sf in $qsCommon + $qsByKind[$qsk]) { $set[(Get-QueryKey $sf)] = $true }
	$script:queryStdByKind[$qsk] = $set
}
# Стандартные поля, которые есть, только если это включено свойством объекта: у заимствованного
# объекта в расширении их нет, пока свойства нет в его копии (замер 8.3.24: Родитель у иерархического
# справочника на оболочке без <Hierarchical> — «Неверный путь к данным»; Код, Наименование — есть).
$script:queryGatedStd = @{}
foreach ($g in @(
	@("Catalog", "Hierarchical", @("Родитель","Parent","ЭтоГруппа","IsFolder")),
	@("ChartOfCharacteristicTypes", "Hierarchical", @("Родитель","Parent","ЭтоГруппа","IsFolder")),
	@("Catalog", "Owners", @("Владелец","Owner")),
	@("InformationRegister", "Periodic", @("Период","Period")),
	@("InformationRegister", "Recorder", @("Регистратор","Recorder","НомерСтроки","LineNumber","Активность","Active")))) {
	foreach ($f in $g[2]) { $script:queryGatedStd["$($g[0])|$(Get-QueryKey $f)"] = $g[1] }
}
function Test-QueryStdField($info, [string]$fieldKey) {
	$gate = $script:queryGatedStd["$($info.Kind)|$fieldKey"]
	if ($gate) { return [bool]$info.Gates[$gate] }
	if ($script:queryStdByKind.ContainsKey($info.Kind)) { return $script:queryStdByKind[$info.Kind].ContainsKey($fieldKey) }
	return $script:queryStdCommon.ContainsKey($fieldKey)
}

# Псевдоним таблицы, ссылка на которую кончается в позиции $pos: «КАК имя» / «AS имя», имя без
# КАК (если это не ключевое слово); параметры виртуальной таблицы в скобках пропускаются.
# $null — псевдонима нет, тогда псевдоним — последний сегмент имени таблицы. Иначе — имя и позиция:
# имя без КАК — тоже определение псевдонима, а не поле.
$script:reTableAlias = New-Object System.Text.RegularExpressions.Regex '\G(?:(КАК|AS)\s+)?([^\W\d]\w*)', ([System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
function Get-QueryTableAlias([string]$q, [int]$pos) {
	$i = $pos
	while ($i -lt $q.Length -and [char]::IsWhiteSpace($q[$i])) { $i++ }
	if ($i -lt $q.Length -and $q[$i] -eq '(') {
		$depth = 0
		while ($i -lt $q.Length) {
			if ($q[$i] -eq '(') { $depth++ } elseif ($q[$i] -eq ')') { $depth--; if ($depth -eq 0) { $i++; break } }
			$i++
		}
		while ($i -lt $q.Length -and [char]::IsWhiteSpace($q[$i])) { $i++ }
	}
	$m = $script:reTableAlias.Match($q, $i)
	if (-not $m.Success) { return $null }
	if (-not $m.Groups[1].Success -and $script:queryAliasStopWords.ContainsKey((Get-QueryKey $m.Groups[2].Value))) { return $null }
	return @{ Name = $m.Groups[2].Value; Index = $m.Groups[2].Index }
}

# Зарезервированные слова языка запросов — полем быть не могут: стоп-слова псевдонима плюс
# литералы и модификаторы. Имена типов (СТРОКА, ДАТА…) и периодов (МЕСЯЦ, ГОД…) сюда не входят:
# это бывают и имена полей. Тип пропускается по позиции — после КАК, как всякое определение
# псевдонима; период — аргументом после запятой внутри скобок (НАЧАЛОПЕРИОДА(Д.Дата, МЕСЯЦ)).
$script:queryReservedWords = @{}
foreach ($kw in $script:queryAliasStopWords.Keys) { $script:queryReservedWords[$kw] = $true }
foreach ($kw in @("КАК","AS","РАЗРЕШЕННЫЕ","ALLOWED","РАЗЛИЧНЫЕ","DISTINCT","ПЕРВЫЕ","TOP","NULL","ИСТИНА",
	"TRUE","ЛОЖЬ","FALSE","НЕОПРЕДЕЛЕНО","UNDEFINED","ВЫБОР","CASE","СПЕЦСИМВОЛ","ESCAPE","BY",
	"ИЕРАРХИЯ","ОБЩИЕ","OVERALL","ПЕРИОДАМИ","PERIODS","УНИЧТОЖИТЬ","DROP","ГРУППИРУЮЩИМ","НАБОРАМ",
	"GROUPING","SETS")) {
	$script:queryReservedWords[(Get-QueryKey $kw)] = $true
}
$script:queryPeriodNames = @{}
foreach ($kw in @("СЕКУНДА","SECOND","МИНУТА","MINUTE","ЧАС","HOUR","ДЕНЬ","DAY","НЕДЕЛЯ","WEEK",
	"МЕСЯЦ","MONTH","КВАРТАЛ","QUARTER","ГОД","YEAR","ДЕКАДА","TENDAYS","ПОЛУГОДИЕ","HALFYEAR","АВТО","AUTO")) {
	$script:queryPeriodNames[(Get-QueryKey $kw)] = $true
}
$script:reFuncParen = New-Object System.Text.RegularExpressions.Regex '\G\s*\('
# Слова, после которых в запросе стоит таблица-источник
$script:querySourceKeywords = @{}
foreach ($kw in @("ИЗ","FROM","СОЕДИНЕНИЕ","JOIN")) { $script:querySourceKeywords[(Get-QueryKey $kw)] = $true }

# Ссылочный тип → вид метаданных: CatalogRef → Catalog и т.п. (у DefinedType и прочих — $null).
function Get-RefKindFromType([string]$typeText) {
	$t = $typeText.Trim()
	$ci = $t.IndexOf(':'); if ($ci -ge 0) { $t = $t.Substring($ci + 1) }
	if ($t -match '^(\w+)Ref\.(\w+)$') { return @{ Kind = $Matches[1]; Name = $Matches[2] } }
	return $null
}

# Что объект предоставляет запросу в контексте расширения — по итоговому составу расширения.
# $null — объекта в расширении нет. Fields: имена заимствованных подобъектов (реквизиты, измерения,
# ресурсы, ТЧ, признаки учёта…); TSCols: колонки заимствованных ТЧ; EnumValues: значения
# перечисления; Types: поле → ссылочный тип (одиночный) для разыменования. Ключи — Get-QueryKey.
$script:extTableInfoCache = @{}
$script:queryFieldKinds = @('Attribute','Dimension','Resource','TabularSection','AddressingAttribute','AccountingFlag','ExtDimensionAccountingFlag','Column','EnumValue')
function Get-ExtTableInfo([string]$kind, [string]$nameKey) {
	$cacheKey = "$kind|$nameKey"
	if ($script:extTableInfoCache.ContainsKey($cacheKey)) { return $script:extTableInfoCache[$cacheKey] }
	$info = $null
	$dir = $childTypeDirMap[$kind]
	$actual = $null
	if ($dir) {
		# Имя — каноническое, из состава расширения: в запросе регистр и Ё/Е произвольны
		foreach ($c in $script:childObjsEl.ChildNodes) {
			if ($c.NodeType -ne 'Element' -or $c.LocalName -ne $kind) { continue }
			if ((Get-QueryKey $c.InnerText.Trim()) -ceq $nameKey) { $actual = $c.InnerText.Trim(); break }
		}
	}
	if ($actual) {
		$f = Join-Path (Join-Path $extDir $dir) "$actual.xml"
		if (Test-Path -LiteralPath $f) {
			$doc = New-Object System.Xml.XmlDocument
			$doc.Load($f)
			$el = $null
			foreach ($c in $doc.DocumentElement.ChildNodes) { if ($c.NodeType -eq 'Element') { $el = $c; break } }
			$info = @{ Kind = $kind; Fields = @{}; TSCols = @{}; EnumValues = @{}; Types = @{}; Gates = @{} }
			if ($el) {
				$pr = $el.SelectSingleNode("*[local-name()='Properties']")
				if ($pr) {
					$hv = $pr.SelectSingleNode("*[local-name()='Hierarchical']")
					$info.Gates['Hierarchical'] = [bool]($hv -and $hv.InnerText.Trim() -ceq 'true')
					$info.Gates['Owners'] = [bool]($pr.SelectSingleNode("*[local-name()='Owners']/*"))
					$pv = $pr.SelectSingleNode("*[local-name()='InformationRegisterPeriodicity']")
					$info.Gates['Periodic'] = [bool]($pv -and $pv.InnerText.Trim() -and $pv.InnerText.Trim() -cne 'Nonperiodical')
					$wv = $pr.SelectSingleNode("*[local-name()='WriteMode']")
					$info.Gates['Recorder'] = [bool]($wv -and $wv.InnerText.Trim() -ceq 'RecorderSubordinate')
				}
				foreach ($sub in $el.SelectNodes("*[local-name()='ChildObjects']/*")) {
					# Поля таблицы — только данные: команды, формы, макеты и т.п. полями не бывают
					if ($script:queryFieldKinds -notcontains $sub.LocalName) { continue }
					$nm = $sub.SelectSingleNode("*[local-name()='Properties']/*[local-name()='Name']")
					if (-not $nm) { continue }
					$k = Get-QueryKey $nm.InnerText.Trim()
					if ($sub.LocalName -eq 'EnumValue') { $info.EnumValues[$k] = $true; continue }
					$info.Fields[$k] = $true
					$types = @($sub.SelectNodes("*[local-name()='Properties']/*[local-name()='Type']/*[local-name()='Type']"))
					if ($types.Count -eq 1) {
						$rk = Get-RefKindFromType $types[0].InnerText
						if ($rk) { $info.Types[$k] = $rk }
					}
					if ($sub.LocalName -eq 'TabularSection') {
						$cols = @{}
						foreach ($cn in $sub.SelectNodes("*[local-name()='ChildObjects']/*/*[local-name()='Properties']/*[local-name()='Name']")) {
							$cols[(Get-QueryKey $cn.InnerText.Trim())] = $true
						}
						$info.TSCols[$k] = $cols
					}
				}
			}
		}
	}
	$script:extTableInfoCache[$cacheKey] = $info
	return $info
}

# Что в ручном запросе динамического списка не разрешится в контексте расширения — список причин;
# пустой — запрос разрешим, тильда не нужна. Проверяется по ИТОГОВОМУ составу расширения, а не по
# прогнозу заимствования: каждая таблица запроса (её объект) должна быть в расширении, её ТЧ,
# значения перечисления — тоже; каждое поле — заимствованным подобъектом или стандартным полем,
# разыменование — по одиночному ссылочному типу до объекта, который тоже есть в расширении.
# Предопределённые, виртуальные таблицы, «*», обращения через скобку и неизвестные слова — не
# разрешаются. Правило консервативное: лишняя тильда — лишь шум, пропущенная — отказ загрузки.
# Сверено с платформой 8.3.24 (оракул — загрузка без тильды).
function Get-DynListQueryUnresolved([string]$queryText) {
	$reasons = New-Object System.Collections.Generic.List[string]
	# Строковые литералы и комментарии — не код запроса; пробелы вокруг точки — часть пути
	$q = [regex]::Replace($queryText, '"(?:[^"]|"")*"|//[^\r\n]*', ' ')
	$q = [regex]::Replace($q, '(?<=[\w)])\s*\.\s*(?=[^\W\d]|\*)', '.')
	$emptyRefKeys = @((Get-QueryKey "ПустаяСсылка"), (Get-QueryKey "EmptyRef"))
	$tsStdKeys = @((Get-QueryKey "Ссылка"), (Get-QueryKey "Ref"), (Get-QueryKey "НомерСтроки"), (Get-QueryKey "LineNumber"))
	$sameObjStd = @((Get-QueryKey "Ссылка"), (Get-QueryKey "Ref"), (Get-QueryKey "Родитель"), (Get-QueryKey "Parent"))
	$refKeys = @((Get-QueryKey "Ссылка"), (Get-QueryKey "Ref"))

	# «*» (кроме КОЛИЧЕСТВО(*)) и обращение через скобку — состав полей не виден
	if ([regex]::IsMatch($q, '(?i)\.\*|(?:(?<![\w.])(?:ВЫБРАТЬ|SELECT|РАЗЛИЧНЫЕ|DISTINCT|РАЗРЕШЕННЫЕ|ALLOWED)|,|\{|(?<![\w.])(?:ПЕРВЫЕ|TOP)\s+\d+)\s*\*')) { $reasons.Add("*") }
	# Области запроса не разбираются: части ОБЪЕДИНИТЬ и вложенные запросы — со своими таблицами
	if ([regex]::IsMatch($q, '(?i)(?<![\w.])(?:ОБЪЕДИНИТЬ|UNION)(?![\w.])')) { $reasons.Add("ОБЪЕДИНИТЬ") }
	if ([regex]::Matches($q, '(?i)(?<![\w.])(?:ВЫБРАТЬ|SELECT)(?![\w.])').Count -gt 1) { $reasons.Add("вложенный запрос") }
	if ([regex]::IsMatch($q, '\)\.[^\W\d]')) { $reasons.Add(").Поле") }

	$pathMatches = @([regex]::Matches($q, '(?<![\w.&])[^\W\d]\w*(?:\.[^\W\d]\w*)+'))
	$aliasPos = New-Object 'System.Collections.Generic.HashSet[int]'
	# Таблицы и их псевдонимы: псевдоним → @{ Info; TS ('' — сам объект) }
	$aliasMap = @{}
	foreach ($pm in $pathMatches) {
		$segs = $pm.Value.Split('.')
		$k0 = Get-QueryKey $segs[0]
		if (-not $script:queryTableKinds.ContainsKey($k0)) { continue }
		$kind = $script:queryTableKinds[$k0]
		$info = Get-ExtTableInfo $kind (Get-QueryKey $segs[1])
		if ($null -eq $info) { $reasons.Add("$($segs[0]).$($segs[1])"); continue }
		$tsKey = ''
		if ($segs.Count -ge 3) {
			$k2 = Get-QueryKey $segs[2]
			if ($segs.Count -eq 3 -and ($emptyRefKeys -ccontains $k2 -or $info.EnumValues.ContainsKey($k2))) { continue }
			if ($segs.Count -eq 3 -and $info.TSCols.ContainsKey($k2)) { $tsKey = $k2 }
			else { $reasons.Add($pm.Value); continue }
		}
		# Псевдоним — только у таблицы-источника (после ИЗ/СОЕДИНЕНИЕ или запятой в их списке). У
		# ссылок в ЗНАЧЕНИЕ(), ТИП(), ВЫРАЗИТЬ(... КАК …), ССЫЛКА … псевдонима нет: фантомный псевдоним
		# закрыл бы от проверки одноимённое поле.
		$bi = $pm.Index - 1
		while ($bi -ge 0 -and [char]::IsWhiteSpace($q[$bi])) { $bi-- }
		$isSource = $false
		if ($bi -ge 0 -and $q[$bi] -eq ',') { $isSource = $true }
		elseif ($bi -ge 0) {
			$we = $bi + 1
			while ($bi -ge 0 -and [char]::IsLetterOrDigit($q[$bi])) { $bi-- }
			$isSource = $script:querySourceKeywords.ContainsKey((Get-QueryKey $q.Substring($bi + 1, $we - $bi - 1)))
		}
		if (-not $isSource) { continue }
		$al = Get-QueryTableAlias $q ($pm.Index + $pm.Length)
		$alias = $segs[-1]
		if ($al) { $alias = $al.Name; [void]$aliasPos.Add($al.Index) }
		$aliasMap[(Get-QueryKey $alias)] = @{ Info = $info; TS = $tsKey }
	}

	# Поле Источник.Поле[.Подполе…]: каждое звено — заимствованный подобъект или стандартное поле
	foreach ($pm in $pathMatches) {
		$segs = $pm.Value.Split('.')
		$k0 = Get-QueryKey $segs[0]
		if ($script:queryTableKinds.ContainsKey($k0)) { continue }
		if (-not $aliasMap.ContainsKey($k0)) { $reasons.Add($pm.Value); continue }
		$curInfo = $aliasMap[$k0].Info; $curTS = $aliasMap[$k0].TS
		$ok = $true
		for ($i = 1; $i -lt $segs.Count; $i++) {
			$fk = Get-QueryKey $segs[$i]
			$last = ($i -eq $segs.Count - 1)
			if ($curTS) {
				# Поле строки ТЧ: колонка (без разыменования) или Ссылка/НомерСтроки
				if ($last -and ($curInfo.TSCols[$curTS].ContainsKey($fk) -or $tsStdKeys -ccontains $fk)) { break }
				if (-not $last -and $refKeys -ccontains $fk) { $curTS = ''; continue }
				$ok = $false; break
			}
			if ($last) {
				if (-not ($curInfo.Fields.ContainsKey($fk) -or (Test-QueryStdField $curInfo $fk))) { $ok = $false }
				break
			}
			# Разыменование: Ссылка/Родитель — тот же объект; реквизит — по его ссылочному типу
			if ($sameObjStd -ccontains $fk -and (Test-QueryStdField $curInfo $fk)) { continue }
			if ($curInfo.Types.ContainsKey($fk)) {
				$t = $curInfo.Types[$fk]
				$curInfo = Get-ExtTableInfo $t.Kind (Get-QueryKey $t.Name)
				if ($null -eq $curInfo) { $ok = $false; break }
				continue
			}
			$ok = $false; break
		}
		if (-not $ok) { $reasons.Add($pm.Value) }
	}

	# Слова без точки. Пропускаются: определение псевдонима (после КАК/AS — в т.ч. имя типа в
	# ВЫРАЗИТЬ), имя функции (перед «(»), зарезервированное слово, период аргументом после запятой
	# внутри скобок. Остальное — поле одной из таблиц запроса: Месяц, Документ, Сумма — и имена полей.
	$aliasDefs = New-Object 'System.Collections.Generic.HashSet[int]'
	foreach ($m in [regex]::Matches($q, '(?i)(?<![\w.])(?:КАК|AS)\s+([^\W\d]\w*)')) { [void]$aliasDefs.Add($m.Groups[1].Index) }
	$commaArgs = New-Object 'System.Collections.Generic.HashSet[int]'
	foreach ($m in [regex]::Matches($q, ',\s*([^\W\d]\w*)')) { [void]$commaArgs.Add($m.Groups[1].Index) }
	$depthAt = New-Object 'int[]' ($q.Length + 1)
	$depth = 0
	for ($ci = 0; $ci -lt $q.Length; $ci++) {
		$depthAt[$ci] = $depth
		if ($q[$ci] -eq '(') { $depth++ } elseif ($q[$ci] -eq ')') { $depth-- }
	}
	foreach ($wm in [regex]::Matches($q, '(?<![\w.&])[^\W\d]\w*(?![\w.])')) {
		if ($aliasDefs.Contains($wm.Index) -or $aliasPos.Contains($wm.Index)) { continue }
		$wk = Get-QueryKey $wm.Value
		if ($script:queryReservedWords.ContainsKey($wk)) { continue }
		if ($script:queryPeriodNames.ContainsKey($wk) -and $commaArgs.Contains($wm.Index) -and $depthAt[$wm.Index] -gt 0) { continue }
		if ($script:reFuncParen.Match($q, $wm.Index + $wm.Length).Success) { continue }
		$found = $false
		foreach ($src in $aliasMap.Values) {
			if ($src.TS) {
				if ($src.Info.TSCols[$src.TS].ContainsKey($wk) -or $tsStdKeys -ccontains $wk) { $found = $true; break }
			} elseif ($src.Info.Fields.ContainsKey($wk) -or (Test-QueryStdField $src.Info $wk)) { $found = $true; break }
		}
		if (-not $found) { $reasons.Add($wm.Value) }
	}

	# Дедуп с учётом регистра — как в py-порте (хеш-таблица PowerShell регистронезависима)
	$seen = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
	return @($reasons | Where-Object { $seen.Add($_) })
}

function Get-MainAttributeInfo {
	param($formEl, [string]$nsStripPattern)

	$mainAttr = $formEl.SelectSingleNode("*[local-name()='Attributes']/*[local-name()='Attribute'][*[local-name()='MainAttribute']='true']")
	if (-not $mainAttr) { return $null }
	$xml = [regex]::Replace($mainAttr.OuterXml, $nsStripPattern, '')
	# id заменяется только в открывающем теге самого реквизита — у вложенных элементов свои
	$xml = [regex]::Replace($xml, '^(<Attribute\s[^>]*?)id="[^"]*"', "`${1}id=`"$script:mainAttrId`"")
	return @{ Name = $mainAttr.GetAttribute("name"); Xml = $xml }
}

function Collect-FormDataPaths {
	param([string]$formXmlPath, [string]$mainAttrName)

	# Корень путей — имя основного реквизита формы: «Объект» у формы объекта, «Список» у формы
	# списка, «Запись» у формы записи регистра. Зашитый «Объект» не находил ничего у необъектных
	# форм, и в оболочку не заимствовалось ни одного дочернего объекта.
	$root = [regex]::Escape($mainAttrName)

	$enc = New-Object System.Text.UTF8Encoding($true)
	$content = [System.IO.File]::ReadAllText($formXmlPath, $enc)

	$firstLevel = @{}
	$deepPaths = @()

	# Scan every data-binding tag (DataPath/TitleDataPath/FooterDataPath/HeaderDataPath/MultipleValue*)
	# for Объект.* references — picture-path tags carry picture indices, not data attributes.
	foreach ($tag in $script:formBindingDataTags) {
		$bms = [regex]::Matches($content, "<$tag>[^<]*\b$root\.(\w+(?:\.\w+)*)</$tag>")
		foreach ($m in $bms) {
			$path = $m.Groups[1].Value
			$segments = $path.Split(".")
			$seg0 = $segments[0]
			if ($script:standardFields -contains $seg0) { continue }
			$firstLevel[$seg0] = $true
			if ($segments.Count -ge 2) {
				if ($script:standardFields -contains $segments[1]) { continue }
				$deepPaths += ,$segments
			}
		}
	}

	# Also scan <Field>Объект.X</Field> — object attributes referenced by filter/conditional-appearance
	# fields (and dynamic lists), not via a *DataPath binding (e.g. УдалитьЮрФизЛицо). Designer borrows these too.
	$fieldMatches = [regex]::Matches($content, "<Field>[^<]*\b$root\.(\w+(?:\.\w+)*)</Field>")
	foreach ($m in $fieldMatches) {
		$path = $m.Groups[1].Value
		$segments = $path.Split(".")
		$seg0 = $segments[0]
		if ($script:standardFields -contains $seg0) { continue }
		$firstLevel[$seg0] = $true
		if ($segments.Count -ge 2) {
			if ($script:standardFields -contains $segments[1]) { continue }
			$deepPaths += ,$segments
		}
	}

	# Also scan <AdditionalColumns table="Объект.X"> — доп. колонки табличной части, объявленные в
	# самой форме (напр. Объект.Товары.Артикул). Такая ТЧ может больше нигде на форме не встречаться,
	# и без её заимствования платформа отвергает форму: «Неверный путь к данным».
	$acMatches = [regex]::Matches($content, "<AdditionalColumns table=`"$root\.(\w+)`"")
	foreach ($m in $acMatches) {
		$seg0 = $m.Groups[1].Value
		if ($script:standardFields -contains $seg0) { continue }
		$firstLevel[$seg0] = $true
	}

	# Текст запроса динамического списка — такое же место ссылки на реквизиты объекта, как DataPath.
	# Конфигуратор заимствует всё, что упомянуто в запросе: на эталоне Issue66Example2 это 21 из 27
	# дочерних объектов, совпадение с ним точное в обе стороны. У списка без ручного запроса
	# (<QueryText> нет) заимствуется только видимое на форме — эталон Issue66Example3.
	# Разбирать язык запросов не нужно: имена-кандидаты отфильтрует Resolve-SourceAttributes по
	# реальному составу объекта, поэтому лишние слова из запроса безвредны.
	foreach ($qm in [regex]::Matches($content, '(?s)<QueryText>(.*?)</QueryText>')) {
		foreach ($w in [regex]::Matches($qm.Groups[1].Value, '[\w]+')) {
			$word = $w.Value
			if ($script:standardFields -contains $word) { continue }
			$firstLevel[$word] = $true
		}
	}

	# Deduplicate deep paths (each is the full segment list after the root)
	$seen = @{}
	$uniqueDeep = @()
	foreach ($dp in $deepPaths) {
		$key = $dp -join "."
		if (-not $seen.ContainsKey($key)) {
			$seen[$key] = $true
			$uniqueDeep += ,$dp
		}
	}

	return @{ FirstLevel = $firstLevel; DeepPaths = $uniqueDeep }
}

# --- 11c. Resolve source attributes and tabular sections ---
function Resolve-SourceAttributes {
	param([string]$typeName, [string]$objName, $firstLevelNames)
	# $firstLevelNames: hashtable of names, or $null for "all"
	# Имена сверяются ключом запроса (регистр, Ё/Е): слова приходят и из текста запроса списка,
	# а правило тильды (Get-DynListQueryUnresolved) считает их найденными по тому же ключу.
	$flKeys = $null
	if ($null -ne $firstLevelNames) {
		$flKeys = @{}
		foreach ($flk in $firstLevelNames.Keys) { $flKeys[(Get-QueryKey $flk)] = $true }
	}

	$dirName = $childTypeDirMap[$typeName]
	$srcFile = Join-Path (Join-Path $cfgDir $dirName) "${objName}.xml"
	if (-not (Test-Path $srcFile)) {
		Write-Error "Source object not found: $srcFile"
		exit 1
	}

	$srcDoc = New-Object System.Xml.XmlDocument
	$srcDoc.PreserveWhitespace = $false
	$srcDoc.Load($srcFile)

	$srcNs = New-Object System.Xml.XmlNamespaceManager($srcDoc.NameTable)
	$srcNs.AddNamespace("md", $script:mdNs)
	$srcNs.AddNamespace("xr", $script:xrNs)
	$srcNs.AddNamespace("v8", $script:v8Ns)

	$srcEl = $null
	foreach ($c in $srcDoc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $srcEl = $c; break }
	}
	if (-not $srcEl) { Write-Error "No metadata element in source: $srcFile"; exit 1 }

	$childObjs = $srcEl.SelectSingleNode("md:ChildObjects", $srcNs)
	if (-not $childObjs) { return @{ Attributes = @(); TabularSections = @(); ExtraProps = @{} } }

	$attrs = @()
	$tabSections = @()
	# Стандартная ТЧ видов субконто плана счетов: нужна форме (или режим All) — переносятся свойства
	# ExtDimensionTypes/MaxExtDimensionCount и признаки учёта субконто
	$wantExtDim = $typeName -eq 'ChartOfAccounts' -and ($null -eq $flKeys -or $flKeys.ContainsKey((Get-QueryKey 'ExtDimensionTypes')) -or
		$flKeys.ContainsKey((Get-QueryKey 'ВидыСубконто')))

	foreach ($child in $childObjs.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }

		# Реквизит объекта, измерение и ресурс регистра — один и тот же вид дочернего объекта с
		# точки зрения заимствования, различается только имя элемента. Конфигуратор переносит их
		# своим видом (эталон Issue66Example2: у регистра <Dimension> x3 и <Resource>), поэтому вид
		# запоминается и выпускается как есть — иначе измерение уехало бы в файл как <Attribute>.
		if ($script:childObjectKinds -ccontains $child.LocalName) {
			$nameNode = $child.SelectSingleNode("md:Properties/md:Name", $srcNs)
			if (-not $nameNode) { continue }
			$attrName = $nameNode.InnerText
			# Признак учёта субконто — колонка стандартной ТЧ видов субконто (Объект.ВидыСубконто.<Признак>):
			# идёт вместе с ней, а не по первому сегменту пути
			if ($child.LocalName -eq 'ExtDimensionAccountingFlag') {
				if (-not $wantExtDim) { continue }
			} elseif ($null -ne $flKeys -and -not $flKeys.ContainsKey((Get-QueryKey $attrName))) { continue }

			$uuid = $child.GetAttribute("uuid")
			$typeNode = $child.SelectSingleNode("md:Properties/md:Type", $srcNs)
			$typeXml = if ($typeNode) { $typeNode.OuterXml } else { "" }
			# Strip namespace declarations from Type
			$typeXml = [regex]::Replace($typeXml, '\s+xmlns(?::\w+)?="[^"]*"', '')

			$attrs += @{ Name = $attrName; Uuid = $uuid; TypeXml = $typeXml; Kind = $child.LocalName }
		}
		elseif ($child.LocalName -eq 'TabularSection') {
			$nameNode = $child.SelectSingleNode("md:Properties/md:Name", $srcNs)
			if (-not $nameNode) { continue }
			$tsName = $nameNode.InnerText
			if ($null -ne $flKeys -and -not $flKeys.ContainsKey((Get-QueryKey $tsName))) { continue }

			$tsUuid = $child.GetAttribute("uuid")

			# Extract GeneratedTypes from InternalInfo
			$tsGenTypes = @()
			$iiNode = $child.SelectSingleNode("md:InternalInfo", $srcNs)
			if ($iiNode) {
				$gtNodes = $iiNode.SelectNodes("xr:GeneratedType", $srcNs)
				foreach ($gt in $gtNodes) {
					$tsGenTypes += @{
						Name     = $gt.GetAttribute("name")
						Category = $gt.GetAttribute("category")
						TypeId   = $gt.SelectSingleNode("xr:TypeId", $srcNs).InnerText
						ValueId  = $gt.SelectSingleNode("xr:ValueId", $srcNs).InnerText
					}
				}
			}

			# Extract ALL child attributes of TabularSection
			$tsAttrs = @()
			$tsChildObjs = $child.SelectSingleNode("md:ChildObjects", $srcNs)
			if ($tsChildObjs) {
				foreach ($tsChild in $tsChildObjs.ChildNodes) {
					if ($tsChild.NodeType -ne 'Element' -or $tsChild.LocalName -ne 'Attribute') { continue }
					$tsAttrName = $tsChild.SelectSingleNode("md:Properties/md:Name", $srcNs)
					if (-not $tsAttrName) { continue }
					$tsAttrUuid = $tsChild.GetAttribute("uuid")
					$tsTypeNode = $tsChild.SelectSingleNode("md:Properties/md:Type", $srcNs)
					$tsTypeXml = if ($tsTypeNode) { $tsTypeNode.OuterXml } else { "" }
					$tsTypeXml = [regex]::Replace($tsTypeXml, '\s+xmlns(?::\w+)?="[^"]*"', '')
					$tsAttrs += @{ Name = $tsAttrName.InnerText; Uuid = $tsAttrUuid; TypeXml = $tsTypeXml }
				}
			}

			$tabSections += @{ Name = $tsName; Uuid = $tsUuid; GeneratedTypes = $tsGenTypes; Attributes = $tsAttrs }
		}
	}

	# Extract extra Properties for main object enrichment (Hierarchical, CodeLength, etc.)
	# Ordered so PS emits the same property order as the Python port (dict preserves insertion order).
	$extraProps = [ordered]@{}
	$propsNode = $srcEl.SelectSingleNode("md:Properties", $srcNs)
	if ($propsNode) {
		# NumberPeriodicity сюда НЕ входит: платформа считает его модификацией настроек нумерации и
		# тогда требует объявить ещё и <Numerator/>, иначе /UpdateDBCfg падает — «отключать
		# контролируемость свойства "Нумератор" недопустимо». Конфигуратор его не переносит
		# (эталон заимствования документа: NumberType/NumberLength/NumberAllowedLength и всё).
		# Загрузку это не ломает, ошибка вылезает только на обновлении конфигурации БД.
		# FoldersOnTop сюда НЕ входит: платформа его у заимствованной оболочки не хранит — при
		# загрузке молча выбрасывает (проверено раундтрипом: записали, выгрузили обратно, свойства
		# нет). Конфигуратор его тоже не переносит. Остальные из списка сохраняются.
		$propsToExtract = @("Hierarchical","CodeLength","DescriptionLength","CodeType","CodeAllowedLength",
			"NumberType","NumberLength","NumberAllowedLength")
		foreach ($pName in $propsToExtract) {
			$pNode = $propsNode.SelectSingleNode("md:${pName}", $srcNs)
			if ($pNode) { $extraProps[$pName] = $pNode.InnerText }
		}
		# Стандартная ТЧ видов субконто плана счетов видна форме расширения, только если в оболочке есть
		# ExtDimensionTypes и MaxExtDimensionCount, а ПВХ видов субконто заимствован (замер 8.3.24, 8.3.27).
		# ПВХ нет в источнике — свойства не переносим: ссылка на незаимствованный объект не загрузится.
		$edtNode = $propsNode.SelectSingleNode("md:ExtDimensionTypes", $srcNs)
		$maxNode = $propsNode.SelectSingleNode("md:MaxExtDimensionCount", $srcNs)
		if ($wantExtDim -and $edtNode -and $maxNode -and $edtNode.InnerText.Trim()) {
			$edm = [regex]::Match($edtNode.InnerText.Trim(), '^(\w+)\.(.+)$')
			$edFound = $edm.Success -and $childTypeDirMap.ContainsKey($edm.Groups[1].Value) -and
				(Test-Path (Join-Path (Join-Path $cfgDir $childTypeDirMap[$edm.Groups[1].Value]) "$($edm.Groups[2].Value).xml"))
			if ($edFound) {
				$extraProps["ExtDimensionTypes"] = $edtNode.InnerText.Trim()
				$extraProps["MaxExtDimensionCount"] = $maxNode.InnerText.Trim()
			} else {
				Warn "  ${typeName}.${objName}: виды субконто $($edtNode.InnerText.Trim()) не найдены в конфигурации-источнике — ТЧ видов субконто форме расширения не будет видна"
			}
		}
	}

	return @{ Attributes = $attrs; TabularSections = $tabSections; ExtraProps = $extraProps }
}

# --- 11d. Build adopted attribute XML ---
function Build-AdoptedAttributeXml {
	param([string]$name, [string]$sourceUuid, [string]$typeXml, [string]$indent, [string]$kind = "Attribute")

	$newUuid = [guid]::NewGuid().ToString()
	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("${indent}<${kind} uuid=`"${newUuid}`">") | Out-Null
	$sb.AppendLine("${indent}`t<InternalInfo/>") | Out-Null
	$sb.AppendLine("${indent}`t<Properties>") | Out-Null
	$sb.AppendLine("${indent}`t`t<ObjectBelonging>Adopted</ObjectBelonging>") | Out-Null
	$sb.AppendLine("${indent}`t`t<Name>${name}</Name>") | Out-Null
	$sb.AppendLine("${indent}`t`t<Comment/>") | Out-Null
	$sb.AppendLine("${indent}`t`t<ExtendedConfigurationObject>${sourceUuid}</ExtendedConfigurationObject>") | Out-Null
	$sb.AppendLine("${indent}`t`t${typeXml}") | Out-Null
	$sb.AppendLine("${indent}`t</Properties>") | Out-Null
	$sb.Append("${indent}</${kind}>") | Out-Null
	return $sb.ToString()
}

# --- 11e. Build adopted tabular section XML ---
function Build-AdoptedTabularSectionXml {
	param([string]$tsName, [string]$sourceUuid, $generatedTypes, $childAttrs, [string]$indent)

	$newUuid = [guid]::NewGuid().ToString()
	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("${indent}<TabularSection uuid=`"${newUuid}`">") | Out-Null

	# InternalInfo with GeneratedTypes (new UUIDs, referencing source names)
	if ($generatedTypes -and $generatedTypes.Count -gt 0) {
		$sb.AppendLine("${indent}`t<InternalInfo>") | Out-Null
		foreach ($gt in $generatedTypes) {
			$newTid = [guid]::NewGuid().ToString()
			$newVid = [guid]::NewGuid().ToString()
			$sb.AppendLine("${indent}`t`t<xr:GeneratedType name=`"$($gt.Name)`" category=`"$($gt.Category)`">") | Out-Null
			$sb.AppendLine("${indent}`t`t`t<xr:TypeId>${newTid}</xr:TypeId>") | Out-Null
			$sb.AppendLine("${indent}`t`t`t<xr:ValueId>${newVid}</xr:ValueId>") | Out-Null
			$sb.AppendLine("${indent}`t`t</xr:GeneratedType>") | Out-Null
		}
		$sb.AppendLine("${indent}`t</InternalInfo>") | Out-Null
	} else {
		$sb.AppendLine("${indent}`t<InternalInfo/>") | Out-Null
	}

	$sb.AppendLine("${indent}`t<Properties>") | Out-Null
	$sb.AppendLine("${indent}`t`t<ObjectBelonging>Adopted</ObjectBelonging>") | Out-Null
	$sb.AppendLine("${indent}`t`t<Name>${tsName}</Name>") | Out-Null
	$sb.AppendLine("${indent}`t`t<Comment/>") | Out-Null
	$sb.AppendLine("${indent}`t`t<ExtendedConfigurationObject>${sourceUuid}</ExtendedConfigurationObject>") | Out-Null
	$sb.AppendLine("${indent}`t</Properties>") | Out-Null

	# ChildObjects with all attributes
	if ($childAttrs -and $childAttrs.Count -gt 0) {
		$sb.AppendLine("${indent}`t<ChildObjects>") | Out-Null
		foreach ($ca in $childAttrs) {
			$caXml = Build-AdoptedAttributeXml $ca.Name $ca.Uuid $ca.TypeXml "${indent}`t`t"
			$sb.AppendLine($caXml) | Out-Null
		}
		$sb.AppendLine("${indent}`t</ChildObjects>") | Out-Null
	} else {
		$sb.AppendLine("${indent}`t<ChildObjects/>") | Out-Null
	}

	$sb.Append("${indent}</TabularSection>") | Out-Null
	return $sb.ToString()
}

# --- 11f. Collect reference types from attribute Type XML strings ---
function Collect-ReferenceTypes {
	param([string[]]$typeXmls)

	# Порядок первого упоминания: от него зависит порядок заимствования в ChildObjects
	$result = [ordered]@{}
	foreach ($typeXml in $typeXmls) {
		# cfg:CatalogRef.XXX, cfg:EnumRef.XXX, cfg:DocumentRef.XXX, etc.
		$refMatches = [regex]::Matches($typeXml, 'cfg:(\w+)Ref\.(\w+)')
		foreach ($m in $refMatches) {
			$refPrefix = $m.Groups[1].Value  # e.g. "Catalog", "Enum", "Document"
			$objName = $m.Groups[2].Value
			$key = "${refPrefix}.${objName}"
			if (-not $result.Contains($key)) {
				$result[$key] = @{ TypeName = $refPrefix; ObjName = $objName }
			}
		}
		# cfg:DefinedType.XXX (via v8:TypeSet or v8:Type)
		$dtMatches = [regex]::Matches($typeXml, 'cfg:DefinedType\.(\w+)')
		foreach ($m in $dtMatches) {
			$dtName = $m.Groups[1].Value
			$key = "DefinedType.${dtName}"
			if (-not $result.Contains($key)) {
				$result[$key] = @{ TypeName = "DefinedType"; ObjName = $dtName }
			}
		}
	}
	return @($result.Values)
}

# --- 11g. Merge adopted attributes into existing extension object XML ---
function Merge-AttributesIntoObject {
	param([string]$typeName, [string]$objName, $attrsToAdd)

	$dirName = $childTypeDirMap[$typeName]
	$objFile = Join-Path (Join-Path $extDir $dirName) "${objName}.xml"
	if (-not (Test-Path $objFile)) {
		Warn "Cannot merge attributes: $objFile not found"
		return
	}

	$objDoc = New-Object System.Xml.XmlDocument
	$objDoc.PreserveWhitespace = $true
	$objDoc.Load($objFile)

	$objNs = New-Object System.Xml.XmlNamespaceManager($objDoc.NameTable)
	$objNs.AddNamespace("md", $script:mdNs)

	$objEl = $null
	foreach ($c in $objDoc.DocumentElement.ChildNodes) {
		if ($c.NodeType -eq 'Element') { $objEl = $c; break }
	}
	if (-not $objEl) { Warn "No type element in $objFile"; return }

	# Нет своего <ChildObjects> — его создаст Insert-OwnChildOrDie
	$childObjs = $objEl.SelectSingleNode("md:ChildObjects", $objNs)

	# Имена всех прямых детей своего ChildObjects — дедуп для любого вида (реквизит, измерение, признак)
	$existingNames = @{}
	if ($childObjs) {
		foreach ($c in $childObjs.ChildNodes) {
			if ($c.NodeType -ne 'Element') { continue }
			$nameNode = $c.SelectSingleNode("md:Properties/md:Name", $objNs)
			if ($nameNode) { $existingNames[$nameNode.InnerText.Trim()] = $true }
		}
	}

	$added = 0
	foreach ($attr in $attrsToAdd) {
		if ($existingNames.ContainsKey($attr.Name)) { continue }
		$added++
	}

	if ($added -gt 0) {
		# Build all adopted attributes as text and do string-level insertion
		$attrParts = New-Object System.Collections.Generic.List[object]
		foreach ($attr in $attrsToAdd) {
			if ($existingNames.ContainsKey($attr.Name)) { continue }
			$kind = if ($attr.Kind) { $attr.Kind } else { "Attribute" }
			$attrParts.Add(@{ Tag = $kind; Xml = (Build-AdoptedAttributeXml $attr.Name $attr.Uuid $attr.TypeXml "`t`t`t" $kind) })
		}

		# Save via text manipulation to avoid namespace issues with InnerXml
		# Стиль исходника снимаем ДО записи: правка чужого файла наследует его BOM/EOL/заголовок
		# (#44/#46/#47), новый файл получает канон выгрузки. Зеркало _detect_xml_style в py-порту.
		$style3 = Detect-XmlStyle $objFile
		$settings3 = New-Object System.Xml.XmlWriterSettings
		$settings3.Encoding = New-Object System.Text.UTF8Encoding($true)
		$settings3.Indent = $false
		$settings3.NewLineHandling = [System.Xml.NewLineHandling]::None
		$memStream3 = New-Object System.IO.MemoryStream
		$writer3 = [System.Xml.XmlWriter]::Create($memStream3, $settings3)
		$objDoc.Save($writer3)
		$writer3.Flush(); $writer3.Close()
		$text3 = [System.Text.Encoding]::UTF8.GetString($memStream3.ToArray())
		$memStream3.Close()
		# Самозакрытый элемент раскрывается текстом, а не пробельным узлом в DOM: тот давал
		# лишнюю строку с табуляцией перед первым <Attribute> (у Конфигуратора пустых строк нет).
		# Стоит ДО Finalize-XmlText, чтобы схлопывание пустых тегов накрыло и вставленные реквизиты.
		foreach ($part in $attrParts) {
			$text3 = Insert-OwnChildOrDie $text3 $part.Xml $part.Tag $typeName $objFile
		}
		$text3 = Finalize-XmlText $text3 $style3
		$writeBom3 = ($null -eq $style3) -or $style3.bom
		[System.IO.File]::WriteAllText($objFile, $text3, (New-Object System.Text.UTF8Encoding($writeBom3)))
		Info "  Merged $added attribute(s) into: $objFile"
	}
}

# Блок <TabularSection> с именем $tsName среди прямых детей СОБСТВЕННОГО <ChildObjects> объекта:
# @{ Start; End } в тексте, $null — нет. Прямые дети — по глубине, как в Insert-IntoOwnChildObjectsByCanon;
# имя ТЧ — первый <Name> блока (в InternalInfo имён нет), без учёта регистра, как имена 1С. Реквизит с тем же
# именем — не ТЧ.
function Find-OwnTabularSectionSpan([string]$text, [string]$tsName) {
	$mOpen = [regex]::Match($text, '<ChildObjects\b[^>]*?(/?)>')
	if (-not $mOpen.Success -or $mOpen.Groups[1].Value) { return $null }
	$closes = [regex]::Matches($text, '</ChildObjects\s*>')
	if ($closes.Count -eq 0) { return $null }
	$bodyStart = $mOpen.Index + $mOpen.Length
	$bodyEnd = $closes[$closes.Count - 1].Index
	if ($bodyEnd -lt $bodyStart) { return $null }
	$depth = 0
	$tsStart = -1
	foreach ($m in [regex]::Matches($text.Substring($bodyStart, $bodyEnd - $bodyStart), '<(/?)([\w:.-]+)[^>]*?(/?)>')) {
		if ($m.Groups[1].Value) {
			$depth--
			if ($depth -eq 0 -and $tsStart -ge 0) {
				$end = $bodyStart + $m.Index + $m.Length
				$nm = [regex]::Match($text.Substring($tsStart, $end - $tsStart), '<Name>([^<]*)</Name>')
				if ($nm.Success -and $nm.Groups[1].Value -eq $tsName) { return @{ Start = $tsStart; End = $end } }
				$tsStart = -1
			}
			continue
		}
		if ($depth -eq 0) { $tsStart = if ($m.Groups[2].Value -ceq 'TabularSection') { $bodyStart + $m.Index } else { -1 } }
		if (-not $m.Groups[3].Value) { $depth++ }
	}
	return $null
}

# Колонки источника — в уже заимствованную ТЧ объекта расширения (недостающие по имени; свои колонки
# и порядок остальных не трогаем). Возвращает число добавленных; ТЧ нет — -1.
function Merge-ColumnsIntoTabularSection {
	param([string]$typeName, [string]$objName, [string]$tsName, $cols)

	$objFile = Join-Path (Join-Path $extDir $childTypeDirMap[$typeName]) "${objName}.xml"
	$style = Detect-XmlStyle $objFile
	$text = [System.IO.File]::ReadAllText($objFile, (New-Object System.Text.UTF8Encoding($true)))
	$span = Find-OwnTabularSectionSpan $text $tsName
	if (-not $span) { return -1 }
	$block = $text.Substring($span.Start, $span.End - $span.Start)
	# Имена колонок — все <Name> блока, кроме первого (имя самой ТЧ)
	$existing = @{}
	$first = $true
	foreach ($nm in [regex]::Matches($block, '<Name>([^<]*)</Name>')) {
		if ($first) { $first = $false; continue }
		$existing[$nm.Groups[1].Value] = $true
	}
	$ls = if ($span.Start -gt 0) { $text.LastIndexOf("`n", $span.Start - 1) + 1 } else { 0 }
	$colIndent = $text.Substring($ls, $span.Start - $ls) + "`t`t"
	$added = 0
	foreach ($c in $cols) {
		if ($existing.ContainsKey($c.Name)) { continue }
		$newBlock = Insert-IntoOwnChildObjectsByCanon $block (Build-AdoptedAttributeXml $c.Name $c.Uuid $c.TypeXml $colIndent) "Attribute" "TabularSection"
		if ($null -eq $newBlock) { Warn "  Tabular section ${tsName} has no <ChildObjects> — attribute $($c.Name) not added"; break }
		$block = $newBlock
		$existing[$c.Name] = $true
		$added++
	}
	if ($added -gt 0) {
		$text = $text.Substring(0, $span.Start) + $block + $text.Substring($span.End)
		[System.IO.File]::WriteAllText($objFile, $text, (Get-StyleEncoding $style))
		Info "  Merged $added attribute(s) into tabular section ${tsName}: $objFile"
	}
	return $added
}

# --- 11h. Borrow-MainAttribute orchestrator ---
# Ссылочные типы → объекты-оболочки в расширении (кто уже заимствован — пропускается)
# Объект-оболочка в расширении: кто уже заимствован — пропускается, без источника — предупреждение.
function Borrow-ObjectShell([string]$typeName, [string]$objName) {
	if (-not $childTypeDirMap.ContainsKey($typeName)) {
		Warn "  Unknown object type: ${typeName}.${objName}"
		return
	}
	if (Test-ObjectAdopted $typeName $objName) {
		Info "  Already borrowed: ${typeName}.${objName}"
		return
	}
	if (Test-ObjectExists $typeName $objName) {
		Warn "  Extension object exists but is not adopted: ${typeName}.${objName} — skipping auto-borrow"
		return
	}
	$srcFile = Join-Path (Join-Path $cfgDir $childTypeDirMap[$typeName]) "${objName}.xml"
	if (-not (Test-Path $srcFile)) {
		Warn "  Source not found: ${typeName}.${objName}"
		return
	}
	$src = Read-SourceObject $typeName $objName
	$borrowedXml = Build-BorrowedObjectXml $typeName $objName $src.Uuid $src.Properties
	$targetDir = Join-Path $extDir $childTypeDirMap[$typeName]
	if (-not (Test-Path $targetDir)) {
		New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
	}
	$targetFile = Join-Path $targetDir "${objName}.xml"
	[System.IO.File]::WriteAllText($targetFile, $borrowedXml, (New-Object System.Text.UTF8Encoding($true)))
	Add-ToChildObjects $typeName $objName
	$script:borrowedFiles += $targetFile
	Info "  Auto-borrowed: ${typeName}.${objName}"
	# Оболочка определяемого типа несёт его состав: объекты из состава — оболочками (эталон
	# Конфигуратора). Без них ниже 8.3.25 загрузка падает: «Неизвестное имя типа».
	if ($typeName -eq "DefinedType" -and $src.Properties.ContainsKey("__TypeXml")) {
		foreach ($rt in (Collect-ReferenceTypes @($src.Properties["__TypeXml"]))) {
			Borrow-ObjectShell $rt.TypeName $rt.ObjName
		}
	}
}

# Единственный объект, на который ведёт ссылочный тип: <Вид>Ref.<Имя> или определяемый тип из одной
# такой ссылки (состав — из источника). Составной, примитивный, неизвестный вид — $null: дальше
# такого типа путь формы не продолжается. Определяемый тип раскрывается один раз: в его составе
# определяемых типов не бывает.
function Resolve-SingleRefTarget([string]$typeXml, [bool]$allowDefined = $true) {
	$types = @([regex]::Matches($typeXml, '<v8:(?:Type|TypeSet)>([^<]+)</v8:(?:Type|TypeSet)>') | ForEach-Object { $_.Groups[1].Value })
	if ($types.Count -ne 1) { return $null }
	$dt = [regex]::Match($types[0], '^(?:\w+:)?DefinedType\.(\w+)$')
	if ($dt.Success -and -not $allowDefined) { return $null }
	if ($dt.Success) {
		$dtFile = Join-Path (Join-Path $cfgDir $childTypeDirMap["DefinedType"]) "$($dt.Groups[1].Value).xml"
		if (-not (Test-Path $dtFile)) { return $null }
		$dtSrc = Read-SourceObject "DefinedType" $dt.Groups[1].Value
		if (-not $dtSrc.Properties.ContainsKey("__TypeXml")) { return $null }
		return Resolve-SingleRefTarget $dtSrc.Properties["__TypeXml"] $false
	}
	$ref = [regex]::Match($types[0], '^(?:\w+:)?(\w+)Ref\.(\w+)$')
	if (-not $ref.Success -or -not $childTypeDirMap.ContainsKey($ref.Groups[1].Value)) { return $null }
	return @{ TypeName = $ref.Groups[1].Value; ObjName = $ref.Groups[2].Value }
}

function Borrow-ReferenceTypeShells {
	param([string[]]$typeXmls)

	$refTypes = @(Collect-ReferenceTypes $typeXmls)
	Info "  Reference types to borrow: $($refTypes.Count)"

	foreach ($rt in $refTypes) {
		Borrow-ObjectShell $rt.TypeName $rt.ObjName
	}
}

# Владелец общей формы — из ТИПА её основного реквизита (эталон УТ CommonMain):
# <Вид>Object.Имя / <Вид>RecordManager.Имя → объект; DynamicList → объект из <MainTable>;
# ConstantsSet → константы по путям формы. Примитив, тип без имени (ReportObject — любой отчёт),
# список без MainTable → владельца нет: в расширение идёт только сам реквизит формы.
$script:commonFormOwnerKinds = [ordered]@{
	'CatalogObject'='Catalog'; 'DocumentObject'='Document'; 'DataProcessorObject'='DataProcessor'; 'ReportObject'='Report'
	'ChartOfCharacteristicTypesObject'='ChartOfCharacteristicTypes'; 'ChartOfAccountsObject'='ChartOfAccounts'
	'ChartOfCalculationTypesObject'='ChartOfCalculationTypes'; 'ExchangePlanObject'='ExchangePlan'
	'BusinessProcessObject'='BusinessProcess'; 'TaskObject'='Task'
	'InformationRegisterRecordManager'='InformationRegister'; 'InformationRegisterRecordSet'='InformationRegister'
	'AccumulationRegisterRecordSet'='AccumulationRegister'
}
function Resolve-CommonFormOwner {
	param($formEl)

	$mainAttr = $formEl.SelectSingleNode("*[local-name()='Attributes']/*[local-name()='Attribute'][*[local-name()='MainAttribute']='true']")
	if (-not $mainAttr) { return $null }
	$typeNode = $mainAttr.SelectSingleNode("*[local-name()='Type']/*[local-name()='Type']")
	$typeText = if ($typeNode) { $typeNode.InnerText.Trim() } else { "" }
	if ($typeText -ceq 'cfg:ConstantsSet') { return @{ Kind = 'Constants'; MainName = $mainAttr.GetAttribute("name") } }
	$m = [regex]::Match($typeText, '^cfg:(\w+)\.(\w+)$')
	if ($m.Success -and $script:commonFormOwnerKinds.Contains($m.Groups[1].Value)) {
		return @{ Kind = 'Object'; TypeName = $script:commonFormOwnerKinds[$m.Groups[1].Value]; ObjName = $m.Groups[2].Value; ByType = $true }
	}
	if ($typeText -ceq 'cfg:DynamicList') {
		$mt = $mainAttr.SelectSingleNode(".//*[local-name()='MainTable']")
		if ($mt) {
			$mtm = [regex]::Match($mt.InnerText.Trim(), '^(\w+)\.(\w+)$')
			if ($mtm.Success -and $childTypeDirMap.ContainsKey($mtm.Groups[1].Value)) {
				return @{ Kind = 'Object'; TypeName = $mtm.Groups[1].Value; ObjName = $mtm.Groups[2].Value }
			}
		}
	}
	return $null
}

# Объект, по которому разрешаются пути формы объекта: тип основного реквизита <Вид>Object.Имя и т.п.,
# а не владелец формы — форма обработки с основным реквизитом DocumentObject.X видит реквизиты X (замер
# 8.3.24, #120). Список (DynamicList) и прочие типы — владелец формы, как раньше.
function Resolve-MainAttributeObject {
	param($formEl, [string]$typeName, [string]$objName)

	$o = Resolve-CommonFormOwner $formEl
	if ($o -and $o.Kind -eq 'Object' -and $o.ByType) { return @{ TypeName = $o.TypeName; ObjName = $o.ObjName } }
	return @{ TypeName = $typeName; ObjName = $objName }
}

# Набор констант как основной реквизит общей формы: заимствуются константы, пути на которые есть
# в форме (<Реквизит>.<Константа>), — с типом как в источнике; их ссылочные типы — оболочками
# (эталон УТ CommonMain: НастройкаПереводаТекста → две константы + перечисление из типа).
function Borrow-FormConstants {
	param([string]$srcFormXmlPath, [string]$mainName)

	Info "Borrowing constants for main attribute ${mainName} (ConstantsSet)..."
	$names = (Collect-FormDataPaths $srcFormXmlPath $mainName).FirstLevel
	$encBom = New-Object System.Text.UTF8Encoding($true)
	$typeXmls = @()
	foreach ($cName in @($names.Keys)) {
		$cSrcFile = Join-Path (Join-Path $cfgDir "Constants") "${cName}.xml"
		if (-not (Test-Path $cSrcFile)) { continue }
		$cDoc = New-Object System.Xml.XmlDocument
		# С пробелами: вложенные отступы типа в источнике — ровно та же глубина, что в расширении
		$cDoc.PreserveWhitespace = $true
		$cDoc.Load($cSrcFile)
		$cTypeNode = $cDoc.SelectSingleNode("//*[local-name()='Constant']/*[local-name()='Properties']/*[local-name()='Type']")
		$cTypeXml = if ($cTypeNode) { ([regex]::Replace($cTypeNode.OuterXml, '\s+xmlns(?::\w+)?="[^"]*"', '') -replace "`r?`n", "`r`n") } else { "" }
		if ($cTypeXml) { $typeXmls += $cTypeXml }
		# Тип — последним свойством, после ExtendedConfigurationObject (как у Конфигуратора)
		$addType = {
			param([string]$xml)
			([regex]'(?<ind>[ \t]*)<ExtendedConfigurationObject>[^<]*</ExtendedConfigurationObject>').Replace($xml, {
				param($mm) $mm.Value + "`r`n" + $mm.Groups['ind'].Value + $cTypeXml
			}, 1)
		}
		if (Test-ObjectAdopted "Constant" $cName) {
			# Заимствованная раньше оболочкой (-Object Constant.X) — без типа: дописываем, как при
			# слиянии реквизитов в уже заимствованный объект
			$extCFile = Join-Path (Join-Path $extDir "Constants") "${cName}.xml"
			$extCText = [System.IO.File]::ReadAllText($extCFile, $encBom)
			if ($cTypeXml -and $extCText -cnotmatch '<Type>') {
				[System.IO.File]::WriteAllText($extCFile, (& $addType $extCText), $encBom)
				Info "  Added type: Constant.${cName}"
			} else {
				Info "  Already borrowed: Constant.${cName}"
			}
			continue
		}
		if (Test-ObjectExists "Constant" $cName) {
			Warn "  Extension object exists but is not adopted: Constant.${cName} — skipping borrow"
			continue
		}
		$src = Read-SourceObject "Constant" $cName
		$borrowedXml = Build-BorrowedObjectXml "Constant" $cName $src.Uuid $src.Properties
		if ($cTypeXml) { $borrowedXml = & $addType $borrowedXml }
		$targetDir = Join-Path $extDir "Constants"
		if (-not (Test-Path $targetDir)) { New-Item -ItemType Directory -Path $targetDir -Force | Out-Null }
		$targetFile = Join-Path $targetDir "${cName}.xml"
		[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $encBom)
		Add-ToChildObjects "Constant" $cName
		$script:borrowedFiles += $targetFile
		Info "  Borrowed: Constant.${cName}"
	}
	Borrow-ReferenceTypeShells $typeXmls
}

function Borrow-MainAttribute {
	param([string]$typeName, [string]$objName, [string]$formName, [string]$mode, [string]$srcFormXmlPath = "")

	$dirName = $childTypeDirMap[$typeName]
	Info "Borrowing main attribute for ${typeName}.${objName} (mode: $mode)..."
	# Путь к исходной форме: у общей формы его передают явно (владелец выведен из типа реквизита)
	if (-not $srcFormXmlPath) {
		$srcFormXmlPath = Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $cfgDir $dirName) $objName) "Forms") $formName) "Ext/Form.xml"
	}

	# Step 1: Collect DataPaths (Form mode) or take all (All mode)
	$firstLevelNames = $null
	$deepPaths = @()
	if ($mode -eq "Form") {
		if (-not (Test-Path $srcFormXmlPath)) {
			Write-Error "Source Form.xml not found: $srcFormXmlPath"
			exit 1
		}
		# Имя основного реквизита исходной формы — корень путей, которые надо собрать
		$dpDoc = New-Object System.Xml.XmlDocument
		$dpDoc.PreserveWhitespace = $true
		$dpDoc.Load($srcFormXmlPath)
		$dpInfo = Get-MainAttributeInfo $dpDoc.DocumentElement '\s+xmlns(?::\w+)?="[^"]*"'
		if (-not $dpInfo) {
			Warn "  У формы нет основного реквизита — заимствовать нечего"
			return
		}
		$dp = Collect-FormDataPaths $srcFormXmlPath $dpInfo.Name
		$firstLevelNames = $dp.FirstLevel
		$deepPaths = $dp.DeepPaths
		Info "  Collected $($firstLevelNames.Count) first-level DataPath references, $($deepPaths.Count) deep paths"
	} else {
		Info "  Mode All: borrowing all attributes and tabular sections"
		# Первый уровень — все реквизиты, но глубокие пути формы те же: объекты по ссылкам из них
		# нужны с показанными реквизитами в любом режиме
		if (Test-Path $srcFormXmlPath) {
			$dpDoc = New-Object System.Xml.XmlDocument
			$dpDoc.PreserveWhitespace = $true
			$dpDoc.Load($srcFormXmlPath)
			$dpInfo = Get-MainAttributeInfo $dpDoc.DocumentElement '\s+xmlns(?::\w+)?="[^"]*"'
			if ($dpInfo) { $deepPaths = (Collect-FormDataPaths $srcFormXmlPath $dpInfo.Name).DeepPaths }
		}
	}

	# Step 2: Resolve source attributes
	$resolved = Resolve-SourceAttributes $typeName $objName $firstLevelNames
	$srcAttrs = $resolved.Attributes
	$srcTS = $resolved.TabularSections
	$extraProps = $resolved.ExtraProps
	Info "  Resolved: $($srcAttrs.Count) attributes, $($srcTS.Count) tabular section(s)"

	# Identify which FirstLevel names are TabularSections (for deep path filtering)
	$tsNames = @{}
	foreach ($ts in $srcTS) { $tsNames[$ts.Name] = $true }

	# Step 3: Build the adopted content and insert into main object XML
	$objFile = Join-Path (Join-Path $extDir $dirName) "${objName}.xml"

	# Read existing object XML (needed for dedup + enrichment)
	$objStyle = Detect-XmlStyle $objFile
	$objContent = [System.IO.File]::ReadAllText($objFile, (New-Object System.Text.UTF8Encoding($true)))

	# Dedup: skip attributes/TS already present in object's ChildObjects (idempotent re-borrow)
	$existingChildNames = Get-OwnChildObjectNames $objFile
	$insertAttrs = @($srcAttrs | Where-Object { -not $existingChildNames.ContainsKey($_.Name) })
	$insertTS = @($srcTS | Where-Object { -not $existingChildNames.ContainsKey($_.Name) })

	# Оболочка уже наследует кодовые свойства. Дополнительные свойства main-attribute
	# вставляем в их канонические позиции по порядку свойств источника — иначе повторный
	# проход кладёт CodeLength перед уже существующими Hierarchical/DescriptionLength.
	$srcOrder = @()
	$srcOrderFile = Join-Path (Join-Path $cfgDir $dirName) "$objName.xml"
	if (Test-Path $srcOrderFile) {
		$ordDoc = New-Object System.Xml.XmlDocument
		$ordDoc.Load($srcOrderFile)
		$ordProps = $ordDoc.SelectSingleNode("/*/*/*[local-name()='Properties']")
		if ($ordProps) {
			foreach ($ch in $ordProps.ChildNodes) {
				if ($ch.NodeType -eq 'Element') { $srcOrder += $ch.LocalName }
			}
		}
	}

	# Узлы заимствуемого содержимого: тег + XML. Место каждому — по канону вида при вставке
	$contentParts = New-Object System.Collections.Generic.List[object]
	foreach ($attr in $insertAttrs) {
		$attrKind = if ($attr.Kind) { $attr.Kind } else { "Attribute" }
		$contentParts.Add(@{ Tag = $attrKind; Xml = (Build-AdoptedAttributeXml $attr.Name $attr.Uuid $attr.TypeXml "`t`t`t" $attrKind) })
	}
	foreach ($ts in $insertTS) {
		$contentParts.Add(@{ Tag = "TabularSection"; Xml = (Build-AdoptedTabularSectionXml $ts.Name $ts.Uuid $ts.GeneratedTypes $ts.Attributes "`t`t`t") })
	}

	# Inject extra properties into the object's OWN Properties only — idempotent and anchored to the
	# first ExtendedConfigurationObject (the object's). On re-borrow, adopted attributes each have their
	# own ExtendedConfigurationObject; a global replace would push object props inside every <Attribute>.
	if ($extraProps.Count -gt 0) {
		$propsMatch = [regex]::Match($objContent, '(?s)<Properties>(.*?)</Properties>')
		if ($propsMatch.Success) {
			$block = $propsMatch.Groups[1].Value
			$nl = if ($block.Contains("`r`n")) { "`r`n" } else { "`n" }
			$lines = @($block -split [regex]::Escape($nl))
			$missing = @()
			foreach ($pName in $srcOrder) {
				if ($extraProps.Contains($pName) -and ($block -notmatch "<$pName>")) { $missing += $pName }
			}
			foreach ($pName in $extraProps.Keys) {
				if ($missing -notcontains $pName -and ($block -notmatch "<$pName>")) { $missing += $pName }
			}
			foreach ($pName in $missing) {
				$pIdx = [array]::IndexOf($srcOrder, $pName)
				$insAt = $lines.Count - 1
				if ($pIdx -ge 0) {
					for ($i = 0; $i -lt $lines.Count; $i++) {
						$lm = [regex]::Match($lines[$i], '^\t\t\t<(?:\w+:)?([A-Za-z][A-Za-z0-9]*)>')
						if (-not $lm.Success) { continue }
						$chIdx = [array]::IndexOf($srcOrder, $lm.Groups[1].Value)
						if ($chIdx -gt $pIdx) { $insAt = $i; break }
					}
				}
				if ($insAt -lt 0) { $insAt = 0 }
				if ($insAt -gt $lines.Count) { $insAt = $lines.Count }
				$newLine = "`t`t`t<${pName}>$($extraProps[$pName])</${pName}>"
				$before = @()
				if ($insAt -gt 0) { $before = @($lines[0..($insAt - 1)]) }
				$after = @()
				if ($insAt -lt $lines.Count) { $after = @($lines[$insAt..($lines.Count - 1)]) }
				$lines = @($before) + @($newLine) + @($after)
			}
			$newBlock = $lines -join $nl
			$objContent = $objContent.Substring(0, $propsMatch.Groups[1].Index) + $newBlock + $objContent.Substring($propsMatch.Groups[1].Index + $propsMatch.Groups[1].Length)
		}
	}

	# Добавить заимствованное содержимое в ChildObjects объекта (там уже может лежать <Form>)
	foreach ($part in $contentParts) {
		$objContent = Insert-OwnChildOrDie $objContent $part.Xml $part.Tag $typeName $objFile
	}

	[System.IO.File]::WriteAllText($objFile, $objContent, (Get-StyleEncoding $objStyle))
	Info "  Enriched object: $objFile"

	# ТЧ уже в расширении (заимствована без формы, своими колонками) — колонки, которые нужны форме,
	# доливаются в неё: пропуск по имени оставил бы форму с «Неверный путь к данным Объект.<ТЧ>.<Колонка>»
	foreach ($ts in $srcTS) {
		if (-not $existingChildNames.ContainsKey($ts.Name)) { continue }
		if ((Merge-ColumnsIntoTabularSection $typeName $objName $ts.Name $ts.Attributes) -lt 0) {
			Warn "  $($ts.Name): name is taken in ${typeName}.${objName}, but not by a tabular section — its attributes not borrowed"
		}
	}

	# Step 4: Collect all reference types and borrow as shells
	$allTypeXmls = @()
	foreach ($a in $srcAttrs) { $allTypeXmls += $a.TypeXml }
	foreach ($ts in $srcTS) {
		foreach ($tsa in $ts.Attributes) { $allTypeXmls += $tsa.TypeXml }
	}
	# Типы из <Columns> основного реквизита формы: колонку мы переносим (Borrow-Form), значит и её
	# тип должен быть заимствован — иначе колонка ссылается на DefinedType/справочник, которого в
	# расширении нет. Конфигуратор поступает так же (эталон: DefinedTypes/Артикул при заимствовании
	# формы заказа поставщику).
	$srcFormForCols = $srcFormXmlPath
	if (Test-Path $srcFormForCols) {
		$colsDoc = New-Object System.Xml.XmlDocument
		$colsDoc.PreserveWhitespace = $true
		$colsDoc.Load($srcFormForCols)
		$colsInfo = Get-MainAttributeInfo $colsDoc.DocumentElement '\s+xmlns(?::\w+)?="[^"]*"'
		if ($colsInfo) {
			foreach ($m in [regex]::Matches($colsInfo.Xml, '(?s)<Columns>.*?</Columns>')) { $allTypeXmls += $m.Value }
		}
	}

	Borrow-ReferenceTypeShells $allTypeXmls
	# ПВХ видов субконто, на который ссылается перенесённое свойство ExtDimensionTypes, — оболочкой:
	# иначе «Неизвестный объект метаданных» при загрузке
	if ($extraProps.Contains('ExtDimensionTypes')) {
		$edm = [regex]::Match($extraProps['ExtDimensionTypes'], '^(\w+)\.(.+)$')
		if ($edm.Success) { Borrow-ObjectShell $edm.Groups[1].Value $edm.Groups[2].Value }
	}

	# Step 5: Deep paths — Объект.<Реквизит>.<…> and Объект.<ТЧ>.<Колонка>.<…>. Each reference step borrows
	# its target object with the next segment's attribute (Designer etalon), down the whole chain
	if ($deepPaths.Count -gt 0) {
		Info "  Processing $($deepPaths.Count) deep path(s)..."
		foreach ($segs in $deepPaths) {
			if ($tsNames.ContainsKey($segs[0])) {
				$tsInfo = $srcTS | Where-Object { $_.Name -eq $segs[0] } | Select-Object -First 1
				$startAttr = $tsInfo.Attributes | Where-Object { $_.Name -eq $segs[1] } | Select-Object -First 1
				$next = 2
			} else {
				$startAttr = $srcAttrs | Where-Object { $_.Name -eq $segs[0] } | Select-Object -First 1
				$next = 1
			}
			if (-not $startAttr) { continue }
			$typeXml = $startAttr.TypeXml
			for ($i = $next; $i -lt $segs.Count; $i++) {
				if ($script:standardFields -contains $segs[$i]) { break }
				$target = Resolve-SingleRefTarget $typeXml
				if (-not $target) { break }
				$merged = @(Borrow-DeepTargetAttrs $target.TypeName $target.ObjName @($segs[$i]))
				if ($merged.Count -eq 0) { break }
				$typeXml = $merged[0].TypeXml
			}
		}
	}

	Info "  Main attribute borrowing complete"
}

# --- 11i. Helper: borrow a deep-path target object together with the referenced sub-attributes ---
# Mirrors Designer: the referenced object is adopted WITH the sub-attributes the form shows, otherwise
# the platform rejects the deep DataPath ("Неверный путь к данным"). Returns the merged source attributes
# (Name/TypeXml) — the chain walk continues along their types.
function Borrow-DeepTargetAttrs {
	param([string]$targetTypeName, [string]$targetObjName, $subAttrNames)

	Borrow-ObjectShell $targetTypeName $targetObjName
	if (-not (Test-ObjectAdopted $targetTypeName $targetObjName)) { return @() }

	$subNames = @{}
	foreach ($sn in $subAttrNames) { $subNames[$sn] = $true }
	$subResolved = Resolve-SourceAttributes $targetTypeName $targetObjName $subNames
	if ($subResolved.Attributes.Count -eq 0) { return @() }
	Merge-AttributesIntoObject $targetTypeName $targetObjName $subResolved.Attributes
	# Ссылочные типы смёрженных реквизитов — оболочками
	Borrow-ReferenceTypeShells @($subResolved.Attributes | ForEach-Object { $_.TypeXml })
	return $subResolved.Attributes
}

# --- 12. Helper: build borrowed object XML ---
function Build-BorrowedObjectXml {
	param(
		[string]$typeName,
		[string]$objName,
		[string]$sourceUuid,
		[hashtable]$sourceProps
	)

	$newUuid = [guid]::NewGuid().ToString()
	$internalInfoXml = Build-InternalInfoXml $typeName $objName "`t`t"

	$sb = New-Object System.Text.StringBuilder
	$sb.AppendLine("<?xml version=`"1.0`" encoding=`"UTF-8`"?>") | Out-Null
	$sb.AppendLine("<MetaDataObject $($script:xmlnsDecl) version=`"$($script:formatVersion)`">") | Out-Null
	$sb.AppendLine("`t<${typeName} uuid=`"${newUuid}`">") | Out-Null

	# InternalInfo
	$sb.AppendLine($internalInfoXml) | Out-Null

	# Properties
	$sb.AppendLine("`t`t<Properties>") | Out-Null
	$sb.AppendLine("`t`t`t<ObjectBelonging>Adopted</ObjectBelonging>") | Out-Null
	$sb.AppendLine("`t`t`t<Name>${objName}</Name>") | Out-Null
	$sb.AppendLine("`t`t`t<Comment/>") | Out-Null
	$sb.AppendLine("`t`t`t<ExtendedConfigurationObject>${sourceUuid}</ExtendedConfigurationObject>") | Out-Null

	# CommonModule: extra properties from source
	if ($typeName -eq "CommonModule") {
		foreach ($propName in $commonModuleProps) {
			$propVal = "false"
			if ($sourceProps.ContainsKey($propName)) {
				$propVal = $sourceProps[$propName]
			}
			$sb.AppendLine("`t`t`t<${propName}>${propVal}</${propName}>") | Out-Null
		}
	}

	# DefinedType: emit the carried <Type> definition (needed for the alias to resolve, e.g. totals)
	if ($typeName -eq "DefinedType" -and $sourceProps.ContainsKey("__TypeXml")) {
		$sb.AppendLine("`t`t`t$($sourceProps['__TypeXml'])") | Out-Null
	}

	# Свойства, от которых зависят стандартные поля (см. $script:typeGateProps / $script:typesWithOwners)
	foreach ($gp in @($script:typeGateProps[$typeName])) {
		if ($gp -and $sourceProps.ContainsKey($gp)) {
			$sb.AppendLine("`t`t`t<${gp}>$($sourceProps[$gp])</${gp}>") | Out-Null
		}
	}
	if ($sourceProps.ContainsKey("__OwnersXml")) {
		$sb.AppendLine("`t`t`t$($sourceProps['__OwnersXml'])") | Out-Null
	}

	# Кодовые свойства: наследуются из базы; порядок после Owners, как в выгрузке платформы.
	foreach ($cp in @($script:inheritedCodeProps[$typeName])) {
		if ($cp -and $sourceProps.ContainsKey($cp)) {
			$sb.AppendLine("`t`t`t<${cp}>$($sourceProps[$cp])</${cp}>") | Out-Null
		}
	}

	# Состав заимствованной подсистемы аддитивен: каркас несёт пустой <Content/>, состав источника
	# не копируется. Канон выгрузки платформы (замер 8.5.1.1302): <Content/> последним в Properties.
	if ($typeName -eq "Subsystem") {
		$sb.AppendLine("`t`t`t<Content/>") | Out-Null
	}

	$sb.AppendLine("`t`t</Properties>") | Out-Null

	# ChildObjects (for types that need it)
	if ($sourceProps["__HasChildObjects"] -or ($typesWithChildObjects -contains $typeName)) {
		$sb.AppendLine("`t`t<ChildObjects/>") | Out-Null
	}

	$sb.AppendLine("`t</${typeName}>") | Out-Null
	$sb.Append("</MetaDataObject>") | Out-Null

	return $sb.ToString()
}

# --- 13. Helper: add object to extension ChildObjects ---
# Стиль существующего файла для round-trip-сохранения: BOM / EOL / регистр encoding /
# финальный перенос. $null → файл новый (сохранить текущее поведение).
# Реестр семьи: tests/skills/check-inline-drift.mjs.
# Кодировка записи с BOM, как был у файла ($style — Detect-XmlStyle до записи; файла не было — с BOM)
function Get-StyleEncoding($style) {
	return (New-Object System.Text.UTF8Encoding(($null -eq $style) -or $style.bom))
}

function Detect-XmlStyle([string]$path) {
	if (-not (Test-Path -LiteralPath $path)) { return $null }
	$raw = [System.IO.File]::ReadAllBytes($path)
	$bom = ($raw.Length -ge 3 -and $raw[0] -eq 0xEF -and $raw[1] -eq 0xBB -and $raw[2] -eq 0xBF)
	$body = if ($bom) { [System.Text.Encoding]::UTF8.GetString($raw, 3, $raw.Length - 3) } else { [System.Text.Encoding]::UTF8.GetString($raw) }
	$head = if ($body.Length -gt 200) { $body.Substring(0, 200) } else { $body }
	$m = [regex]::Match($head, 'encoding="([^"]+)"')
	return @{
		bom = $bom
		crlf = $body.Contains("`r`n")
		enc = $(if ($m.Success) { $m.Groups[1].Value } else { "utf-8" })
		finalNl = $body.EndsWith("`n")
	}
}

# Привести текст XmlWriter к стилю оригинала; для НОВОГО файла ($null) — к канону выгрузки
# Конфигуратора: encoding="UTF-8", CRLF, без перевода строки в конце.
# Реестр семьи: tests/skills/check-inline-drift.mjs.
function Finalize-XmlText([string]$text, $style) {
	if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) { $text = $text.Substring(1) }
	$encDecl = $(if ($style) { $style.enc } else { "UTF-8" })
	$text = $text.Replace('encoding="utf-8"', 'encoding="' + $encDecl + '"')
	# Пустой элемент: XmlWriter отдаёт `<a />`, Конфигуратор пишет `<a/>`. Внутри
	# CDATA/комментария ` />` может быть содержимым (там `>` не экранируется),
	# поэтому они идут первыми ветками альтернации и возвращаются как есть.
	$text = [regex]::Replace($text, '(?s)<!\[CDATA\[.*?\]\]>|<!--.*?-->|(?<=\S) />', { param($m) if ($m.Value -eq ' />') { '/>' } else { $m.Value } })
	$text = ($text -replace "`r`n", "`n").TrimEnd("`n")
	if ($style -and $style.finalNl) { $text += "`n" }
	if (-not $style -or $style.crlf) { $text = $text -replace "`n", "`r`n" }
	return $text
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

# Куда навык ставит новую запись в <ChildObjects> — настройка newObjectPosition.
# databases[].newObjectPosition базы, чей configSrc охватывает каталог родительского XML,
# иначе корневое поле, иначе end. Значения: end — после последнего объекта того же вида
# (так дописывает Конфигуратор); byName — по имени среди объектов того же вида.
# Файл ищем от рабочего каталога вверх, каталог конфигурации — запасной путь: так же
# его ищут support-guard и группа db-*, а скрипт навыка зовут по абсолютному пути, и cwd
# остаётся рабочим каталогом проекта.
# configSrc считается от каталога .v8-project.json, как задокументировано в
# docs/v8-project-guide.md. Реестр семьи: tests/skills/check-inline-drift.mjs.
function Get-NewObjectPosition([string]$cfgDir) {
	try {
		if (-not $cfgDir) { $cfgDir = "." }
		$pj = Find-V8Project (Get-Location).ProviderPath
		if (-not $pj) { $pj = Find-V8Project ([System.IO.Path]::GetFullPath($cfgDir)) }
		if (-not $pj) { return "end" }
		# UTF-8 явно: PS 5.1 читает файл без BOM как ANSI, и configSrc с кириллицей не совпал бы
		$proj = Get-Content -Raw -Encoding UTF8 $pj | ConvertFrom-Json
		$projDir = [System.IO.Path]::GetDirectoryName($pj)
		$cfgFull = [System.IO.Path]::GetFullPath($cfgDir).TrimEnd('\', '/')
		if ($proj.databases) {
			foreach ($db in $proj.databases) {
				if ($db.configSrc -and $db.newObjectPosition) {
					$src = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($projDir, $db.configSrc)).TrimEnd('\', '/')
					if ($cfgFull -eq $src -or $cfgFull.StartsWith($src + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
						if ("$($db.newObjectPosition)" -eq "byName") { return "byName" }
						return "end"
					}
				}
			}
		}
		if ("$($proj.newObjectPosition)" -eq "byName") { return "byName" }
		return "end"
	} catch { return "end" }
}

# Виды, у которых порядок в дереве несёт смысл: автоматически их не упорядочиваем.
# CommonAttribute — исключение самого стандарта (#std467): у общих реквизитов-разделителей
# порядок в дереве задаёт порядок установки параметров сеанса. Subsystem и CommandGroup:
# пока они не перечислены в <SubsystemsOrder> / <GroupsOrder> файла Ext/CommandInterface.xml,
# порядок дерева задаёт порядок в интерфейсе, а платформа эти списки сама не заводит
# (в выгрузке ACC вне GroupsOrder 15 живых групп из 39). Language исключён из осторожности,
# без замера: языков обычно один-два, и в типовых их порядок не алфавитный.
# Явно названный вид сортируется в любом случае.
# Реестр семьи: tests/skills/check-inline-drift.mjs.
function Test-OrderSensitiveType([string]$typeName) {
	return @("CommonAttribute", "Subsystem", "CommandGroup", "Language") -ccontains $typeName
}

# Порядок имён объектов метаданных, как в дереве Конфигуратора.
# Ключ — пары «ранг+символ»: регистр не учитывается, подчёркивание раньше цифр, цифры раньше
# букв, буквы по кодам (латиница раньше кириллицы), ё на месте е. Культурные таблицы не
# используются — они разные на разных ОС и в разных рантаймах, а так оба порта сравнивают
# одинаково везде. Равные ключи разводит ordinal-сравнение исходных строк.
# Возвращает -1 | 0 | 1. Реестр семьи: tests/skills/check-inline-drift.mjs.
function Compare-MetadataNames([string]$a, [string]$b) {
	$keys = @("", "")
	$names = @($a, $b)
	for ($i = 0; $i -lt 2; $i++) {
		$sb = New-Object System.Text.StringBuilder
		foreach ($ch in $names[$i].ToLowerInvariant().ToCharArray()) {
			if ($ch -eq [char]0x0451) { $ch = [char]0x0435 }
			if ([char]::IsDigit($ch)) { [void]$sb.Append('1') }
			elseif ([char]::IsLetter($ch)) { [void]$sb.Append('2') }
			else { [void]$sb.Append('0') }
			[void]$sb.Append($ch)
		}
		$keys[$i] = $sb.ToString()
	}
	$r = [string]::CompareOrdinal($keys[0], $keys[1])
	if ($r -eq 0) { $r = [string]::CompareOrdinal($a, $b) }
	if ($r -lt 0) { return -1 }
	if ($r -gt 0) { return 1 }
	return 0
}

# Есть ли объект в корневом <ChildObjects> расширения (имена 1С без учёта регистра)
function Test-RootChildRegistered([string]$typeName, [string]$objName) {
	foreach ($child in $script:childObjsEl.ChildNodes) {
		if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $typeName -and $child.InnerText -ieq $objName) { return $true }
	}
	return $false
}

function Add-ToChildObjects {
	param([string]$typeName, [string]$objName)

	$cfgIndent = Get-ChildIndent $script:cfgEl

	# Expand self-closing ChildObjects if needed
	if (-not $script:childObjsEl.HasChildNodes -or $script:childObjsEl.IsEmpty) {
		Expand-SelfClosingElement $script:childObjsEl $cfgIndent
	}
	$childIndent = Get-ChildIndent $script:childObjsEl

	$typeIdx = $script:typeOrder.IndexOf($typeName)
	if ($typeIdx -lt 0) {
		Write-Error "Unknown type '$typeName' for ChildObjects ordering"
		exit 1
	}

	# Dedup check
	foreach ($child in $script:childObjsEl.ChildNodes) {
		if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $typeName -and $child.InnerText -eq $objName) {
			Warn "Already in ChildObjects: ${typeName}.${objName}"
			return
		}
	}

	# Место вставки. Вид — по $script:typeOrder; внутри вида — по newObjectPosition: end
	# (по умолчанию) кладёт после последнего объекта того же вида, byName — по имени. Так же
	# заимствует Конфигуратор: в боевых выгрузках расширений ChildObjects не отсортирован.
	# Subsystem по имени не упорядочиваем никогда: порядок подсистем в дереве задаёт порядок
	# разделов в панели.
	$byName = (-not (Test-OrderSensitiveType $typeName) -and (Get-NewObjectPosition $extDir) -eq "byName")
	$insertBefore = $null
	$lastSameType = $null

	foreach ($child in $script:childObjsEl.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		$childTypeIdx = $script:typeOrder.IndexOf($child.LocalName)
		if ($childTypeIdx -lt 0) { continue }

		if ($child.LocalName -eq $typeName) {
			if ($byName -and -not $insertBefore -and (Compare-MetadataNames $child.InnerText $objName) -gt 0) {
				$insertBefore = $child
			}
			$lastSameType = $child
		} elseif ($childTypeIdx -gt $typeIdx -and -not $insertBefore) {
			# First element of a later type -- insert before it
			$insertBefore = $child
		}
	}

	# Create element
	$newEl = $script:xmlDoc.CreateElement($typeName, $script:mdNs)
	$newEl.InnerText = $objName

	if ($insertBefore) {
		Insert-BeforeElement $script:childObjsEl $newEl $insertBefore $childIndent
	} else {
		Insert-BeforeElement $script:childObjsEl $newEl $null $childIndent
	}

	Info "Added to ChildObjects: ${typeName}.${objName}"
}

# --- 14. Process each item ---
$script:borrowedFiles = @()
# Формы с динамическим списком — основная таблица и тильда решаются в конце запуска (шаги 14a, 14c)
$script:dynListForms = @()
$borrowedCount = 0

# Цепочка вложенной подсистемы из сегментов -Object: [A, B, …] или $null.
# Канон: A.Subsystem.B.Subsystem.C (глубина любая); сокращение: A.B (ровно один уровень).
# 'Subsystem' здесь — маркер уровня, а не вид подобъекта: в subObjectKinds его не добавляем.
function Get-SubsystemChain([string]$typeName, [string[]]$segs) {
	if ($typeName -ne 'Subsystem') { return $null }

	# Два сегмента — всегда один уровень вложенности: корректной формы/подобъекта из двух
	# сегментов не бывает, поэтому резервировать слова под вид незачем
	if ($segs.Count -eq 2) { return @($segs[0], $segs[1]) }

	if ($segs.Count -ge 3 -and ($segs.Count % 2) -eq 1) {
		$chain = New-Object System.Collections.Generic.List[string]
		$chain.Add($segs[0])
		for ($i = 1; $i -lt $segs.Count; $i += 2) {
			$marker = $segs[$i]
			if ($synonymMap.ContainsKey($marker)) { $marker = $synonymMap[$marker] }
			if ($marker -cne 'Subsystem') { return $null }
			$chain.Add($segs[$i + 1])
		}
		return $chain.ToArray()
	}
	return $null
}

# Путь файла подсистемы по цепочке: Subsystems/A/Subsystems/B/….xml
function Get-SubsystemRelPath([string]$root, [string[]]$chain) {
	$p = Join-Path $root 'Subsystems'
	for ($i = 0; $i -lt $chain.Count - 1; $i++) {
		$p = Join-Path (Join-Path $p $chain[$i]) 'Subsystems'
	}
	return (Join-Path $p "$($chain[-1]).xml")
}

# Адрес вложенной подсистемы: файл, каталоги, регистрация в родителе, отображаемый путь
function Get-SubsystemLocation([string[]]$chain) {
	$chain = @($chain)
	$extFile = Get-SubsystemRelPath $extDir $chain
	$parentHierarchy = $null; $parentFile = $null
	if ($chain.Count -gt 1) {
		$parentHierarchy = @($chain[0..($chain.Count - 2)])
		$parentFile = Get-SubsystemRelPath $extDir $parentHierarchy
	}
	return @{
		Chain = $chain
		Leaf = $chain[-1]
		ObjName = $chain[-1]
		ExtFile = $extFile
		SrcFile = (Get-SubsystemRelPath $cfgDir $chain)
		Dir = (Split-Path $extFile -Parent)
		SrcDir = (Split-Path (Get-SubsystemRelPath $cfgDir $chain) -Parent)
		ParentHierarchy = $parentHierarchy
		ParentFile = $parentFile
		Display = 'Subsystem.' + ($chain -join '.Subsystem.')
	}
}

# Карта переименований путей; значения, равные старому пути, заменяются транзитивно
# (обмен B -> tmp -> A не должен оставить ключ, указывающий на удалённое имя)
function Set-NestedRenamed([string]$oldDisplay, [string]$newDisplay) {
	foreach ($k in @($script:nestedRenamed.Keys)) {
		if ($script:nestedRenamed[$k] -ieq $oldDisplay) { $script:nestedRenamed[$k] = $newDisplay }
	}
	$script:nestedRenamed[$oldDisplay] = $newDisplay
}

# Путь элемента к имени после переименования предка: применяем самый длинный ключ, пока путь
# меняется (предок и потомок могут переименоваться в одном запуске). Цикл при обмене A<->B
# останавливает набор уже пройденных путей — одного шага в обмене достаточно.
function Convert-NestedItemName([string]$item) {
	$cur = $item
	$seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
	[void]$seen.Add($cur)
	while ($true) {
		$best = $null
		foreach ($k in @($script:nestedRenamed.Keys)) {
			$hit = ($cur -ieq $k) -or $cur.StartsWith($k + '.Subsystem.', [System.StringComparison]::OrdinalIgnoreCase)
			if ($hit -and (-not $best -or $k.Length -gt $best.Length)) { $best = $k }
		}
		if (-not $best) { break }
		$next = $script:nestedRenamed[$best] + $cur.Substring($best.Length)
		if ($seen.Contains($next)) { break }
		[void]$seen.Add($next)
		$cur = $next
	}
	return $cur
}

# Есть ли дочерняя подсистема в собственном <ChildObjects> родительского файла
function Test-ChildInSubsystem([string]$parentFile, [string]$childName) {
	if (-not (Test-Path -LiteralPath $parentFile)) { return $false }
	$t = [System.IO.File]::ReadAllText($parentFile)
	$co = Get-XmlChild $t (Get-MdRoot $t) 'ChildObjects'
	foreach ($c in (Get-XmlChildren $t $co)) {
		if ($c.Local -ceq 'Subsystem' -and (Get-XmlInner $t $c).Trim() -ieq $childName) { return $true }
	}
	return $false
}

# Переименование записи в <ChildObjects> родителя; нет записи — добавить
function Rename-ChildInSubsystem([string]$parentFile, [string]$old, [string]$new) {
	if (-not (Test-Path -LiteralPath $parentFile)) { return }
	$style = Detect-XmlStyle $parentFile
	$t = [System.IO.File]::ReadAllText($parentFile, (Get-StyleEncoding $style))
	$re = [regex]::new(('(<Subsystem>)\s*' + [regex]::Escape($old) + '\s*(</Subsystem>)'), [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
	$n = $re.Replace($t, { param($m) $m.Groups[1].Value + $new + $m.Groups[2].Value })
	if ($n -cne $t) {
		[System.IO.File]::WriteAllText($parentFile, $n, (Get-StyleEncoding $style))
		return
	}
	Register-ChildInSubsystem $parentFile $new
}

# Заимствованная подсистема с указанной связью где угодно в дереве расширения (для отказа
# при переносе между родителями). Возвращает display-путь или $null.
function Find-ExtSubsystemByUuid([string]$uuid, [string]$dir, [string[]]$chain) {
	if (-not (Test-Path -LiteralPath $dir)) { return $null }
	foreach ($f in (Get-ChildItem -LiteralPath $dir -Filter '*.xml' -File | Sort-Object Name)) {
		$t = [System.IO.File]::ReadAllText($f.FullName)
		if ($t -notmatch '<ObjectBelonging>Adopted</ObjectBelonging>') { continue }
		$root = Get-MdRoot $t
		$link = Get-ElementLink $t $root
		$fullChain = @($chain) + $f.BaseName
		if ($link -and $link -ieq $uuid) { return ('Subsystem.' + ($fullChain -join '.Subsystem.')) }
		$childDir = Join-Path (Join-Path $dir $f.BaseName) 'Subsystems'
		$r = Find-ExtSubsystemByUuid $uuid $childDir $fullChain
		if ($r) { return $r }
	}
	return $null
}

# Display-путь по файлу подсистемы (для сообщений о дубле связи)
function Get-SubsystemDisplayFromFile([string]$file) {
	# GetFullPath раскрывает короткие имена (NSHIRO~1) — иначе длина префикса не совпадёт
	$root = [System.IO.Path]::GetFullPath((Join-Path $extDir 'Subsystems'))
	$fileFull = [System.IO.Path]::GetFullPath($file)
	if (-not $fileFull.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase)) { return '' }
	$rel = $fileFull.Substring($root.Length).TrimStart('\', '/')
	$parts = $rel -split '[\\/]'
	$names = @()
	for ($i = 0; $i -lt $parts.Count; $i++) {
		if ($i -eq $parts.Count - 1) { $names += [System.IO.Path]::GetFileNameWithoutExtension($parts[$i]) }
		elseif ($parts[$i] -ine 'Subsystems') { $names += $parts[$i] }
	}
	return ('Subsystem.' + ($names -join '.Subsystem.'))
}

# Все заимствованные подсистемы (в любом месте дерева) с этой связью, кроме самого файла
# Связь → display-пути всех adopted-подсистем дерева; строится один раз за запуск.
# Сбрасывается ($null) после переименования/создания файлов подсистем.
$script:extSubsystemLinkIndex = $null
function Get-ExtSubsystemLinkIndex {
	if ($null -ne $script:extSubsystemLinkIndex) { return $script:extSubsystemLinkIndex }
	$idx = @{}
	$root = Join-Path $extDir 'Subsystems'
	if (Test-Path -LiteralPath $root) {
		foreach ($f in (Get-ChildItem -LiteralPath $root -Recurse -Filter '*.xml' -File | Sort-Object FullName)) {
			$full = [System.IO.Path]::GetFullPath($f.FullName)
			$t = [System.IO.File]::ReadAllText($full)
			$l = Get-ElementLink $t (Get-MdRoot $t)
			if (-not $l) { continue }
			$key = $l.ToLowerInvariant()
			if (-not $idx.ContainsKey($key)) { $idx[$key] = @() }
			$idx[$key] += Get-SubsystemDisplayFromFile $full
		}
	}
	$script:extSubsystemLinkIndex = $idx
	return $idx
}

function Find-DuplicateSubsystemLinks([string]$uuid, [string]$selfFile) {
	$idx = Get-ExtSubsystemLinkIndex
	$selfDisplay = Get-SubsystemDisplayFromFile $selfFile
	return @($idx[$uuid.ToLowerInvariant()] | Where-Object { $_ -and $_ -ine $selfDisplay })
}

# Элемент -Object: тип (синоним → английское имя), объект, форма и путь к её Form.xml в источнике.
# Error — текст отказа для неверного элемента.
function Split-BorrowItem([string]$item) {
	$fmtHint = "expected 'Type.Name', 'Type.Name.Form.FormName', 'Type.Name.<Kind>.<SubName>' or 'Type.Name.TabularSection.<TS>.Attribute.<Attribute>'"
	$dotIdx = $item.IndexOf(".")
	if ($dotIdx -lt 1) { return @{ Error = "Invalid format '${item}', $fmtHint" } }
	$typeName = $item.Substring(0, $dotIdx)
	$remainder = $item.Substring($dotIdx + 1)
	# Resolve Russian synonym to English type name
	if ($synonymMap.ContainsKey($typeName)) { $typeName = $synonymMap[$typeName] }
	if (-not $childTypeDirMap.ContainsKey($typeName)) { return @{ Error = "Unknown type '${typeName}'" } }
	# Имена метаданных без точек — разбор по сегментам: Имя | Имя.Form.Ф | Имя.<Вид>.<П> | Имя.TabularSection.<ТЧ>.Attribute.<К>
	$segs = $remainder.Split('.')
	if ($segs -contains '') { return @{ Error = "Invalid format '${item}', $fmtHint" } }
	# Вложенная подсистема: Subsystem.A.Subsystem.B (канон) или Subsystem.A.B (сокращение)
	if ($typeName -eq 'Subsystem') {
		$chain = Get-SubsystemChain $typeName $segs
		if ($chain) {
			return @{ TypeName = $typeName; ObjName = $chain[-1]; FormName = $null; IsCommonForm = $false
				DirName = $childTypeDirMap[$typeName]; SrcFormXml = $null
				Hierarchy = $chain; IsNestedSubsystem = $true
				SubKind = $null; SubName = $null; ColName = $null }
		}
	}
	$objName = $segs[0]
	$formName = $null; $subKind = $null; $subName = $null; $colName = $null
	if ($segs.Count -eq 1) {
	} elseif ($segs.Count -eq 3 -and $segs[1] -ceq 'Form') {
		$formName = $segs[2]
	} elseif ($segs.Count -eq 3 -and $script:subObjectKinds -ccontains $segs[1]) {
		$subKind = $segs[1]; $subName = $segs[2]
	} elseif ($segs.Count -eq 5 -and $segs[1] -ceq 'TabularSection' -and $segs[3] -ceq 'Attribute') {
		$subKind = 'TabularSection'; $subName = $segs[2]; $colName = $segs[4]
	} elseif ($segs.Count -eq 3) {
		return @{ Error = "Unsupported child object kind '$($segs[1])' in '${item}': expected Form, $($script:subObjectKinds -join ', ')" }
	} else {
		return @{ Error = "Invalid format '${item}', $fmtHint" }
	}
	# Вид подобъекта — из канона ChildObjects своего типа: измерения у документа нет
	if ($subKind) {
		$order = (Get-ObjectChildOrder)[$typeName]
		if (-not $order -or $order -cnotcontains $subKind) { return @{ Error = "${typeName} has no child objects of kind ${subKind} ('${item}')" } }
	}
	# Общая форма — сама форма: «CommonForm.X» заимствуется вместе с содержимым, владельца у неё нет
	$isCommonForm = $typeName -eq 'CommonForm'
	if ($isCommonForm) {
		if ($segs.Count -ne 1) { return @{ Error = "Invalid format '${item}': общая форма задаётся как 'CommonForm.Имя'" } }
		$formName = $objName
	}
	$dirName = $childTypeDirMap[$typeName]
	$srcFormXml = $null
	if ($isCommonForm) { $srcFormXml = Join-Path (Join-Path (Join-Path $cfgDir $dirName) $objName) "Ext/Form.xml" }
	elseif ($formName) { $srcFormXml = Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $cfgDir $dirName) $objName) "Forms") $formName) "Ext/Form.xml" }
	return @{ TypeName = $typeName; ObjName = $objName; FormName = $formName; IsCommonForm = $isCommonForm; DirName = $dirName; SrcFormXml = $srcFormXml
		SubKind = $subKind; SubName = $subName; ColName = $colName }
}

# Подобъект в источнике: реквизит/измерение/… своего вида, ТЧ и колонка. Имя сверяется ключом
# запроса, как у Resolve-SourceAttributes; в расширение идёт имя из источника. Нет — Error.
function Resolve-SubObjectSource($pi) {
	$res = Resolve-SourceAttributes $pi.TypeName $pi.ObjName @{ $pi.SubName = $true }
	$key = Get-QueryKey $pi.SubName
	$where = "$($pi.TypeName).$($pi.ObjName)"
	if ($pi.SubKind -ceq 'TabularSection') {
		$ts = $res.TabularSections | Where-Object { (Get-QueryKey $_.Name) -ceq $key } | Select-Object -First 1
		if (-not $ts) { return @{ Error = "TabularSection '$($pi.SubName)' not found in ${where}" } }
		$col = $null
		if ($pi.ColName) {
			$colKey = Get-QueryKey $pi.ColName
			$col = $ts.Attributes | Where-Object { (Get-QueryKey $_.Name) -ceq $colKey } | Select-Object -First 1
			if (-not $col) { return @{ Error = "Attribute '$($pi.ColName)' not found in tabular section ${where}.$($ts.Name)" } }
		}
		return @{ TS = $ts; Col = $col }
	}
	$attr = $res.Attributes | Where-Object { $_.Kind -ceq $pi.SubKind -and (Get-QueryKey $_.Name) -ceq $key } | Select-Object -First 1
	if (-not $attr) { return @{ Error = "$($pi.SubKind) '$($pi.SubName)' not found in ${where}" } }
	return @{ Attr = $attr }
}

# Прямой дочерний элемент объекта по виду и имени (ChildObjects родителя).
function Get-ExtChildElement([string]$text, $parentEl, [string]$kind, [string]$name) {
	$co = Get-XmlChild $text $parentEl 'ChildObjects'
	if (-not $co) { return $null }
	$nameKey = Get-QueryKey $name
	foreach ($c in (Get-XmlChildren $text $co)) {
		if ($c.Local -cne $kind) { continue }
		if ((Get-QueryKey (Get-MdElementName $text $c)) -cne $nameKey) { continue }
		return $c
	}
	return $null
}

# Объект-родитель формы или подобъекта: не заимствован — заимствовать заготовкой
function Ensure-ParentBorrowed([string]$typeName, [string]$objName) {
	if (Test-ObjectAdopted $typeName $objName) { return }
	if (Test-ObjectExists $typeName $objName) { Fail-OwnObjectConflict "$typeName.$objName (parent object)" }
	Info "  Parent object ${typeName}.${objName} not yet borrowed — borrowing first..."
	$src = Read-SourceObject $typeName $objName
	Info "  Source UUID: $($src.Uuid)"
	$borrowedXml = Build-BorrowedObjectXml $typeName $objName $src.Uuid $src.Properties
	$targetDir = Join-Path $extDir $childTypeDirMap[$typeName]
	if (-not (Test-Path $targetDir)) {
		New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
	}
	$targetFile = Join-Path $targetDir "${objName}.xml"
	$enc = New-Object System.Text.UTF8Encoding($true)
	[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $enc)
	Info "  Created: $targetFile"
	Add-ToChildObjects $typeName $objName
	$script:borrowedFiles += $targetFile
}

# Подобъект без формы — как «Добавить в расширение» Конфигуратора: ТЧ пустая (свои колонки — потом,
# meta-edit), реквизит/измерение/колонка — по одному, ссылочные типы — оболочками. Свойства объекта
# (Hierarchical, CodeLength…) не переносятся — Конфигуратор их тут тоже не пишет.
function Borrow-SubObject($pi, $src) {
	$typeName = $pi.TypeName; $objName = $pi.ObjName
	Ensure-ParentBorrowed $typeName $objName
	$objFile = Join-Path (Join-Path $extDir $pi.DirName) "${objName}.xml"
	$objText = [System.IO.File]::ReadAllText($objFile)
	$rootEl = Get-MdRoot $objText
	if ($pi.SubKind -cne 'TabularSection') {
		$attr = $src.Attr
		$existing = Get-ExtChildElement $objText $rootEl $pi.SubKind $attr.Name
		if ($existing) {
			if (-not (Test-ElementAdopted $objText $existing)) {
				Fail-OwnObjectConflict "$typeName.$objName.$($pi.SubKind).$($attr.Name)"
			}
			Info "  Already borrowed: $($pi.SubKind) $($attr.Name)"
		} else {
			Merge-AttributesIntoObject $typeName $objName @($attr)
		}
		Borrow-ReferenceTypeShells @($attr.TypeXml)
		return
	}
	$ts = $src.TS
	$tsEl = Get-ExtChildElement $objText $rootEl 'TabularSection' $ts.Name
	$createdTs = $false
	if ($tsEl) {
		if (-not (Test-ElementAdopted $objText $tsEl)) {
			Fail-OwnObjectConflict "$typeName.$objName.TabularSection.$($ts.Name)"
		}
		Info "  Already borrowed: TabularSection $($ts.Name)"
	} else {
		$style = Detect-XmlStyle $objFile
		$newText = Insert-OwnChildOrDie $objText (Build-AdoptedTabularSectionXml $ts.Name $ts.Uuid $ts.GeneratedTypes @() "`t`t`t") "TabularSection" $typeName $objFile
		[System.IO.File]::WriteAllText($objFile, $newText, (Get-StyleEncoding $style))
		Info "  Borrowed TabularSection $($ts.Name) (no attributes): $objFile"
		$createdTs = $true
	}
	# Собственный реквизит в заимствованную ТЧ этих видов платформа не примет — отказ на обновлении БД.
	# Предупреждаем, когда ТЧ заимствуется под собственные реквизиты — элемент без реквизита источника
	if (-not $src.Col) {
		if ($script:tsOwnColumnsBlocked -ccontains $typeName) {
			Warn "  ${typeName}: own attributes cannot be added to a borrowed tabular section of this kind — the platform rejects them on database update"
		} elseif ($script:tsOwnColumnsFromPlatform.ContainsKey($typeName)) {
			Warn "  ${typeName}: own attributes in a borrowed tabular section are accepted only from platform $($script:tsOwnColumnsFromPlatform[$typeName])"
		}
	}
	if ($src.Col) {
		if (-not $createdTs) {
			$tsElNow = Get-ExtChildElement $objText $rootEl 'TabularSection' $ts.Name
			$colEl = Get-ExtChildElement $objText $tsElNow 'Attribute' $src.Col.Name
			if ($colEl -and -not (Test-ElementAdopted $objText $colEl)) {
				Fail-OwnObjectConflict "$typeName.$objName.TabularSection.$($ts.Name).Attribute.$($src.Col.Name)"
			}
		}
		Merge-ColumnsIntoTabularSection $typeName $objName $ts.Name @($src.Col) | Out-Null
		Borrow-ReferenceTypeShells @($src.Col.TypeXml)
	}
}

# Регистрация дочерней подсистемы в собственном <ChildObjects> заимствованного родителя.
# Файл правится текстом: XmlDocument переписал бы пустые элементы и пробелы.
function Register-ChildInSubsystem([string]$parentFile, [string]$childName) {
	$style = Detect-XmlStyle $parentFile
	$text = [System.IO.File]::ReadAllText($parentFile, (Get-StyleEncoding $style))
	$root = Get-MdRoot $text
	if (-not $root) {
		Write-Error "Cannot parse ${parentFile}"
		exit 1
	}
	$co = Get-XmlChild $text $root 'ChildObjects'
	if ($co) {
		foreach ($c in (Get-XmlChildren $text $co)) {
			if ($c.Local -ceq 'Subsystem' -and (Get-XmlInner $text $c).Trim() -ieq $childName) { return }
		}
	}
	$newText = Insert-OwnChildOrDie $text "`t`t`t<Subsystem>$childName</Subsystem>" 'Subsystem' 'Subsystem' $parentFile
	[System.IO.File]::WriteAllText($parentFile, $newText, (Get-StyleEncoding $style))
	Info "  Registered in parent ChildObjects: $childName"
}

# Заимствование цепочки Subsystem.A[.Subsystem.B…]: предки — каркасами, каждый уровень
# регистрируется в родителе (верхний — в Configuration.xml). Существующие уровни не
# переписываются: повтор безопасен. Проверка связи — до первой записи.
function Borrow-SubsystemChain($pi) {
	$chain = @($pi.Hierarchy)

	for ($i = 0; $i -lt $chain.Count; $i++) {
		$prefix = @($chain[0..$i])
		$extFile = Get-SubsystemRelPath $extDir $prefix
		$srcFile = Get-SubsystemRelPath $cfgDir $prefix
		if (-not (Test-Path -LiteralPath $srcFile)) {
			Write-Error "Source object not found: $srcFile. Extension not changed"
			exit 1
		}
		if (-not (Test-Path -LiteralPath $extFile)) { continue }
		$t = [System.IO.File]::ReadAllText($extFile)
		$r = Get-MdRoot $t
		if (-not $r -or -not (Test-ElementAdopted $t $r)) {
			Write-Error "Subsystem.$($prefix -join '.Subsystem.') exists in the extension but is not borrowed (not Adopted). Extension not changed"
			exit 1
		}
		$link = Get-ElementLink $t $r
		$srcUuid = (Read-SourceHead $srcFile).Uuid
		if ($link -and $srcUuid -and ($link -ine $srcUuid)) {
			Write-Error "Subsystem.$($prefix -join '.Subsystem.') is bound to another source object ($link), the source has $srcUuid — not rebinding. Extension not changed"
			exit 1
		}
	}

	for ($i = 0; $i -lt $chain.Count; $i++) {
		$prefix = @($chain[0..$i])
		$extFile = Get-SubsystemRelPath $extDir $prefix
		$isNew = -not (Test-Path -LiteralPath $extFile)
		if ($isNew) {
			$srcFile = Get-SubsystemRelPath $cfgDir $prefix
			$src = Read-SourceObjectFile $srcFile 'Subsystem'
			$xml = Build-BorrowedObjectXml 'Subsystem' $chain[$i] $src.Uuid $src.Properties
			$targetDir = Split-Path $extFile -Parent
			if (-not (Test-Path -LiteralPath $targetDir)) { New-Item -ItemType Directory -Path $targetDir -Force | Out-Null }
			[System.IO.File]::WriteAllText($extFile, $xml, (New-Object System.Text.UTF8Encoding($true)))
			Set-PropertyStateFlag $extFile 'CommandInterface' $script:formatVersion
			$script:extSubsystemLinkIndex = $null
			$script:borrowedFiles += $extFile
			$script:borrowedCount++
			Info "  Created: $extFile"
		}
		if ($i -eq 0) {
			if (-not (Test-RootChildRegistered 'Subsystem' $chain[0])) { Add-ToChildObjects 'Subsystem' $chain[0] }
		} else {
			$parentFile = Get-SubsystemRelPath $extDir @($chain[0..($i - 1)])
			Register-ChildInSubsystem $parentFile $chain[$i]
		}
		if (-not $isNew) { Info "  Already borrowed: Subsystem.$($prefix -join '.Subsystem.')" }
	}
}

# --- 13b. Актуализация заимствованного (повтор, -Check, -Actualize) ---
# Заимствованное сверяется с источником: связь (ExtendedConfigurationObject) и объявленные свойства.
# Платформа связывает заимствованное ПО ИМЕНИ, ECO — сверка подлинности; контролируется то, что
# объявлено в Properties, режим — <xr:PropertyState> в InternalInfo: нет — проверять и запрещать,
# Notify — проверять, не запрещать, Extended — переопределять, MultiState — у составного типа свой
# режим на часть типов (xr:CheckValue / xr:ExtendValue / xr:NotifyValue). Свойства, которого нет в
# расширении, нет и контроля — его не добавляем. Правки — текстом на месте: XmlDocument переписал бы
# пустые элементы и пробелы файла.
# Режим: Check — только отчёт; Apply (повтор -Object, -Actualize) — правки. Все правки идут по тому же
# UUID (связь, свойства, имя вслед за источником), поэтому данные целы; перепривязку к объекту с другим
# UUID — единственное, что грозит потерей данных, — не делаем, только сообщаем.
$script:actMode = 'Apply'
$script:actRows = New-Object System.Collections.Generic.List[object]
$script:srcHeadCache = @{}
$script:srcUuidIndex = @{}

function New-ActRow([string]$path) {
	$row = @{ Path = $path; Status = $null; Notes = (New-Object System.Collections.Generic.List[object]) }
	$script:actRows.Add($row)
	return $row
}

# Заметка строки отчёта: Applied — правка сделана (в -Check — нет)
# Info — заметка для сведения: на статус строки и код возврата не влияет
function Add-ActNote($row, [string]$text, [bool]$applied, [bool]$info = $false) {
	$row.Notes.Add(@{ Text = $text; Applied = $applied; Info = $info })
}

function Test-EditAllowed {
	return ($script:actMode -ne 'Check')
}

# Элемент XML текстом: позиции тега, содержимого и конца. $pos — на «<» открывающего тега.
$script:reXmlOpen = [regex]'\G<([\w:.-]+)((?:\s+[\w:.-]+\s*=\s*"[^"]*")*)\s*(/?)>'
function Get-XmlElementAt([string]$text, [int]$pos) {
	$m = $script:reXmlOpen.Match($text, $pos)
	if (-not $m.Success) { return $null }
	$name = $m.Groups[1].Value
	$local = if ($name.Contains(':')) { $name.Substring($name.IndexOf(':') + 1) } else { $name }
	$openEnd = $pos + $m.Length
	if ($m.Groups[3].Value -eq '/') {
		return @{ Name = $name; Local = $local; Attrs = $m.Groups[2].Value; Start = $pos; OpenEnd = $openEnd; CloseStart = $openEnd; End = $openEnd; Empty = $true }
	}
	$re = [regex]('<(/?)' + [regex]::Escape($name) + '(?=[\s/>])')
	$depth = 1; $i = $openEnd
	while ($true) {
		$t = $re.Match($text, $i)
		if (-not $t.Success) { return $null }
		$gt = $text.IndexOf('>', $t.Index)
		if ($gt -lt 0) { return $null }
		if ($t.Groups[1].Value -eq '/') {
			$depth--
			if ($depth -eq 0) {
				return @{ Name = $name; Local = $local; Attrs = $m.Groups[2].Value; Start = $pos; OpenEnd = $openEnd; CloseStart = $t.Index; End = $gt + 1; Empty = $false }
			}
		} elseif ($text[$gt - 1] -ne '/') {
			$depth++
		}
		$i = $gt + 1
	}
}

function Get-XmlChildren([string]$text, $el) {
	$res = New-Object System.Collections.Generic.List[object]
	if (-not $el -or $el.Empty) { return ,$res }
	$i = $el.OpenEnd
	while ($i -lt $el.CloseStart) {
		$lt = $text.IndexOf('<', $i)
		if ($lt -lt 0 -or $lt -ge $el.CloseStart) { break }
		if ($lt + 4 -le $text.Length -and $text.Substring($lt, 4) -ceq '<!--') {
			$endC = $text.IndexOf('-->', $lt + 4)
			if ($endC -lt 0 -or $endC -ge $el.CloseStart) { break }
			$i = $endC + 3
			continue
		}
		if ($lt + 9 -le $text.Length -and $text.Substring($lt, 9) -ceq '<![CDATA[') {
			$endD = $text.IndexOf(']]>', $lt + 9)
			if ($endD -lt 0 -or $endD -ge $el.CloseStart) { break }
			$i = $endD + 3
			continue
		}
		$c = Get-XmlElementAt $text $lt
		if (-not $c) { break }
		$res.Add($c)
		$i = $c.End
	}
	return ,$res
}

function Get-XmlChild([string]$text, $el, [string]$local) {
	foreach ($c in (Get-XmlChildren $text $el)) { if ($c.Local -ceq $local) { return $c } }
	return $null
}

function Get-XmlInner([string]$text, $el) {
	if ($el.Empty) { return '' }
	return $text.Substring($el.OpenEnd, $el.CloseStart - $el.OpenEnd)
}

function Get-XmlOuter([string]$text, $el) { return $text.Substring($el.Start, $el.End - $el.Start) }

function Get-XmlAttr($el, [string]$name) {
	$m = [regex]::Match($el.Attrs, '(?:^|\s)' + [regex]::Escape($name) + '\s*=\s*"([^"]*)"')
	if ($m.Success) { return $m.Groups[1].Value }
	return $null
}

# Корневой элемент описания объекта (<Catalog uuid=…>) — первый ребёнок <MetaDataObject>
function Get-MdRoot([string]$text) {
	$mdo = [regex]::Match($text, '<MetaDataObject[\s>]')
	if (-not $mdo.Success) { return $null }
	$doc = Get-XmlElementAt $text $mdo.Index
	if (-not $doc) { return $null }
	$kids = Get-XmlChildren $text $doc
	if ($kids.Count -eq 0) { return $null }
	return $kids[0]
}

function Get-NormXml([string]$s) { return ([regex]::Replace($s, '>\s+<', '><')).Trim() }

function Get-LineIndent([string]$text, [int]$pos) {
	$ls = if ($pos -gt 0) { $text.LastIndexOf("`n", $pos - 1) } else { -1 }
	$ls = $ls + 1
	$pre = $text.Substring($ls, $pos - $ls)
	if ($pre -match '^[ \t]*$') { return $pre }
	return ''
}

# Фрагмент из другого файла — отступы строк с исходного уровня на целевой, переводы строк — как в цели
function Set-FragmentIndent([string]$frag, [string]$from, [string]$to, [string]$eol) {
	$lines = $frag -split "\r?\n"
	for ($i = 1; $i -lt $lines.Count; $i++) {
		if ($lines[$i].StartsWith($from)) { $lines[$i] = $to + $lines[$i].Substring($from.Length) }
	}
	return ($lines -join $eol)
}

function Get-TextEol([string]$text) { if ($text.Contains("`r`n")) { return "`r`n" } else { return "`n" } }

function Apply-TextEdits([string]$text, $edits) {
	$sorted = @($edits | Sort-Object -Property @{ Expression = { $_.Start }; Descending = $true }, @{ Expression = { $_.End }; Descending = $true })
	foreach ($e in $sorted) { $text = $text.Substring(0, $e.Start) + $e.Text + $text.Substring($e.End) }
	return $text
}

# Правка в файл расширения, если режим её разрешает; заметка в отчёт — в любом случае
function Add-ActEdit($ctx, $row, [int]$start, [int]$end, [string]$newText, [string]$note) {
	$ok = Test-EditAllowed
	if ($ok) { $ctx.Edits.Add(@{ Start = $start; End = $end; Text = $newText }) }
	Add-ActNote $row $note $ok
}

# Режимы свойств элемента: имя свойства → состояние из <xr:PropertyState>
function Get-PropertyStates([string]$text, $el) {
	$states = @{}
	$ii = Get-XmlChild $text $el 'InternalInfo'
	if (-not $ii) { return $states }
	foreach ($ps in (Get-XmlChildren $text $ii)) {
		if ($ps.Local -cne 'PropertyState') { continue }
		$p = Get-XmlChild $text $ps 'Property'; $s = Get-XmlChild $text $ps 'State'
		if ($p -and $s) { $states[(Get-XmlInner $text $p).Trim()] = (Get-XmlInner $text $s).Trim() }
	}
	return $states
}

# Элемент <xr:PropertyState> свойства (для удаления недопустимого режима) или $null
function Get-PropertyStateEl([string]$text, $el, [string]$prop) {
	$ii = Get-XmlChild $text $el 'InternalInfo'
	if (-not $ii) { return $null }
	foreach ($ps in (Get-XmlChildren $text $ii)) {
		if ($ps.Local -cne 'PropertyState') { continue }
		$p = Get-XmlChild $text $ps 'Property'
		if ($p -and (Get-XmlInner $text $p).Trim() -ceq $prop) { return $ps }
	}
	return $null
}

# Описание типов: состав (Type / TypeSet / TypeId) и квалификаторы по виду
function Get-TypeModel([string]$text, $typeEl) {
	$types = New-Object System.Collections.Generic.List[string]
	$quals = @{}
	foreach ($c in (Get-XmlChildren $text $typeEl)) {
		if ($c.Local -ceq 'Type' -or $c.Local -ceq 'TypeSet' -or $c.Local -ceq 'TypeId') {
			$types.Add($c.Local + '|' + (Get-XmlInner $text $c).Trim())
		} elseif ($c.Local.EndsWith('Qualifiers')) {
			$quals[$c.Local] = $c
		}
	}
	return @{ Types = $types; Quals = $quals }
}

# Квалификатор, который нужен типу из состава
$script:qualKindByType = @{ 'Type|xs:string' = 'StringQualifiers'; 'Type|xs:decimal' = 'NumberQualifiers'; 'Type|xs:dateTime' = 'DateQualifiers'; 'Type|xs:base64Binary' = 'BinaryDataQualifiers' }
$script:qualOrder = @('NumberQualifiers', 'StringQualifiers', 'DateQualifiers', 'BinaryDataQualifiers')

function Get-QualValue([string]$text, $q, [string]$local) {
	$c = Get-XmlChild $text $q $local
	if ($c) { return (Get-XmlInner $text $c).Trim() }
	return ''
}

# Короткое описание состава типа для отчёта: String(10), Number(10,2), CatalogRef.X
function Format-TypeSummary([string]$text, $model, $kinds) {
	$parts = @()
	foreach ($t in $model.Types) {
		if ($kinds -and $kinds -cnotcontains $t) { continue }
		$v = $t.Substring($t.IndexOf('|') + 1)
		switch ($t) {
			'Type|xs:string' { $q = $model.Quals['StringQualifiers']; $v = if ($q) { "String($(Get-QualValue $text $q 'Length'))" } else { 'String' } }
			'Type|xs:decimal' { $q = $model.Quals['NumberQualifiers']; $v = if ($q) { "Number($(Get-QualValue $text $q 'Digits'),$(Get-QualValue $text $q 'FractionDigits'))" } else { 'Number' } }
			'Type|xs:boolean' { $v = 'Boolean' }
			'Type|xs:dateTime' { $v = 'Date' }
			default { $v = $v -replace '^\w+:', '' }
		}
		$parts += $v
	}
	return ($parts -join ', ')
}

# Сравнение состава типа с источником: те же типы и те же квалификаторы нужных видов
function Test-TypeModelEqual([string]$aText, $a, [string]$bText, $b) {
	if ($a.Types.Count -ne $b.Types.Count) { return $false }
	foreach ($t in $a.Types) { if ($b.Types -cnotcontains $t) { return $false } }
	$keys = @($a.Quals.Keys) + @($b.Quals.Keys) | Select-Object -Unique
	foreach ($k in $keys) {
		$qa = $a.Quals[$k]; $qb = $b.Quals[$k]
		if (-not $qa -or -not $qb) { return $false }
		if ((Get-NormXml (Get-XmlOuter $aText $qa)) -cne (Get-NormXml (Get-XmlOuter $bText $qb))) { return $false }
	}
	return $true
}

# Карта переименований заимствованных объектов: «Вид.ИмяВРасширении» → имя в источнике (ECO найден
# под другим именем). Ссылки расширения на такие объекты сверяются с источником через неё — иначе
# CatalogRef.Старое в типе выглядело бы пропавшим из источника, а фрагмент из источника, вписанный
# до переименования, сослался бы на имя, которого в расширении ещё нет.
$script:extRenames = $null
function Get-ExtRenames {
	if ($null -ne $script:extRenames) { return $script:extRenames }
	$script:extRenames = @{}
	foreach ($it in (Get-AllAdoptedItems)) {
		# Вложенная подсистема — display-путь; плоское чтение по первой точке к ней неприменимо
		$pi = Split-BorrowItem $it
		if ($pi.Error -or $pi.IsNestedSubsystem) { continue }
		$t = $it.Substring(0, $it.IndexOf('.')); $n = $it.Substring($it.IndexOf('.') + 1)
		$text = [System.IO.File]::ReadAllText((Join-Path (Join-Path $extDir $childTypeDirMap[$t]) "$n.xml"))
		$root = Get-MdRoot $text
		if (-not $root) { continue }
		$link = Get-ElementLink $text $root
		if (-not $link) { continue }
		$id = Resolve-FileIdentity (Join-Path $cfgDir $childTypeDirMap[$t]) $n $link
		if ($id.Kind -eq 'Renamed') { $script:extRenames["$t.$n"] = $id.Src.Name }
	}
	return $script:extRenames
}

# Префиксы ссылок на объект вида: сам вид (MDObjectRef), его порождённые типы (CatalogRef, …) и типы
# табличных частей (CatalogTabularSection.Имя.ТЧ, CatalogTabularSectionRow.Имя.ТЧ)
function Get-TypeRefPrefixes([string]$typeName) {
	return @($typeName, "${typeName}TabularSection", "${typeName}TabularSectionRow") + @($script:generatedTypes[$typeName] | ForEach-Object { $_.prefix })
}

# Ссылки на переименованные объекты: $toSource — имена расширения → имена источника, иначе обратно
# Один проход на вид: по очереди обмен именами (A ↔ B) вернул бы первую замену второй, и тип молча
# указал бы на другой объект
function Convert-RenamedRefs([string]$s, [bool]$toSource) {
	$map = Get-ExtRenames
	$byType = @{}
	foreach ($k in @($map.Keys)) {
		$t = $k.Substring(0, $k.IndexOf('.')); $old = $k.Substring($k.IndexOf('.') + 1); $new = $map[$k]
		if (-not $byType.ContainsKey($t)) { $byType[$t] = @{} }
		if ($toSource) { $byType[$t][$old] = $new } else { $byType[$t][$new] = $old }
	}
	foreach ($t in @($byType.Keys)) {
		$tm = $byType[$t]
		$alt = (Get-TypeRefPrefixes $t | Sort-Object -Property Length -Descending | ForEach-Object { [regex]::Escape($_) }) -join '|'
		$re = [regex]('(?<![\w.])((?:' + $alt + ')\.)(' + (New-RenameRegexAlt $tm) + ')(?![\wА-Яа-яЁё])')
		$s = $re.Replace($s, { param($m) $m.Groups[1].Value + $tm[$m.Groups[2].Value] })
	}
	return $s
}

# Часть составного типа (xr:CheckValue / xr:NotifyValue) против источника: типы, которых в источнике
# нет, удаляются (заявленного в источнике больше нет — расширение с ним не применится), квалификаторы — из источника. ExtendValue — переопределение, не трогаем.
# Новые типы источника не добавляем: платформа сверяет заявленное как подмножество (замер М5).
function Sync-TypePart($ctx, $row, $part, [string]$srcText, $srcModel, [string]$label) {
	$text = $ctx.Text
	$pm = Get-TypeModel $text $part
	$keep = @($pm.Types | Where-Object { $srcModel.Types -ccontains (Convert-RenamedRefs $_ $true) })
	$gone = @($pm.Types | Where-Object { $srcModel.Types -cnotcontains (Convert-RenamedRefs $_ $true) })
	$needKinds = @($keep | ForEach-Object { $script:qualKindByType[$_] } | Where-Object { $_ })
	$qualsDiffer = $false
	foreach ($k in $script:qualOrder) {
		$has = $pm.Quals.ContainsKey($k); $need = ($needKinds -ccontains $k) -and $srcModel.Quals.ContainsKey($k)
		if ($has -ne $need) { $qualsDiffer = $true; break }
		if ($has -and (Get-NormXml (Get-XmlOuter $text $pm.Quals[$k])) -cne (Get-NormXml (Get-XmlOuter $srcText $srcModel.Quals[$k]))) { $qualsDiffer = $true; break }
	}
	if ($gone.Count -eq 0 -and -not $qualsDiffer) { return }
	$eol = $ctx.Eol
	$partIndent = Get-LineIndent $text $part.Start
	$kids = Get-XmlChildren $text $part
	$childIndent = if ($kids.Count -gt 0) { Get-LineIndent $text $kids[0].Start } else { $partIndent + "`t" }
	$before = Format-TypeSummary $text $pm $null
	if ($keep.Count -eq 0) {
		# Часть опустела — убираем элемент целиком вместе с его строкой
		$ls = $part.Start - $partIndent.Length
		$cut = $ls; if ($cut -ge $eol.Length -and $text.Substring($cut - $eol.Length, $eol.Length) -eq $eol) { $cut -= $eol.Length }
		Add-ActEdit $ctx $row $cut $part.End '' "${label}: $before -> (removed: not in the source)"
		return
	}
	$sb = New-Object System.Text.StringBuilder
	$sb.Append($text.Substring($part.Start, $part.OpenEnd - $part.Start)) | Out-Null
	foreach ($c in $kids) {
		if (($c.Local -ceq 'Type' -or $c.Local -ceq 'TypeSet' -or $c.Local -ceq 'TypeId') -and $keep -ccontains ($c.Local + '|' + (Get-XmlInner $text $c).Trim())) {
			$sb.Append($eol + $childIndent + (Get-XmlOuter $text $c)) | Out-Null
		}
	}
	foreach ($k in $script:qualOrder) {
		if (($needKinds -ccontains $k) -and $srcModel.Quals.ContainsKey($k)) {
			$sq = $srcModel.Quals[$k]
			$frag = Set-FragmentIndent (Get-XmlOuter $srcText $sq) (Get-LineIndent $srcText $sq.Start) $childIndent $eol
			$sb.Append($eol + $childIndent + $frag) | Out-Null
		}
	}
	$sb.Append($eol + $partIndent + "</$($part.Name)>") | Out-Null
	$afterModel = @{ Types = $keep; Quals = $srcModel.Quals }
	$after = Format-TypeSummary $srcText $afterModel $null
	$note = "${label}: $before -> $after"
	if ($gone.Count -gt 0) { $note += " (removed: not in the source)" }
	Add-ActEdit $ctx $row $part.Start $part.End $sb.ToString() $note
}

# Группы объявленных свойств. Контролируемые (замеры М2/М4/М5, ПР #99) приводятся к источнику по режимам.
# Дополнения — список расширения сливается со списком источника (замер М10: движения документа, состав
# подсистемы): там своё расширения, к источнику не приводим. Прочие — не трогаем, только сообщаем о
# расхождении: свойство может оказаться дополнением, и замена стёрла бы чужое.
$script:controlledProps = @('Type', 'Owners', 'Global', 'ClientManagedApplication', 'Server', 'ExternalConnection',
	'ClientOrdinaryApplication', 'ServerCall', 'Hierarchical', 'CodeLength', 'DescriptionLength', 'CodeType',
	'CodeAllowedLength', 'NumberType', 'NumberLength', 'NumberAllowedLength', 'InformationRegisterPeriodicity',
	'WriteMode', 'LanguageCode', 'RegisteredDocuments', 'ExtDimensionTypes', 'MaxExtDimensionCount')
$script:additiveProps = @('RegisterRecords', 'Content')
# Свойства, для которых Конфигуратор переопределения не предлагает (замер М4). Платформа Extended у них
# принимает, но при выгрузке теряет, и своя же выгрузка не грузится (замеры М15, М16: Hierarchical,
# InformationRegisterPeriodicity) — сверяем как контролируемые, режим убираем
$script:noOverrideProps = @('Hierarchical', 'InformationRegisterPeriodicity', 'WriteMode', 'Global',
	'ClientManagedApplication', 'Server', 'ExternalConnection', 'ClientOrdinaryApplication', 'ServerCall', 'CodeAllowedLength', 'LanguageCode')

# Свойства заимствованного элемента против источника — по режимам
function Sync-AdoptedProperties($ctx, $row, $extEl, [string]$srcText, $srcEl) {
	$text = $ctx.Text
	$props = Get-XmlChild $text $extEl 'Properties'
	$srcProps = Get-XmlChild $srcText $srcEl 'Properties'
	if (-not $props -or -not $srcProps) { return }
	$states = Get-PropertyStates $text $extEl
	$srcKids = @{}
	foreach ($sc in (Get-XmlChildren $srcText $srcProps)) { if (-not $srcKids.ContainsKey($sc.Local)) { $srcKids[$sc.Local] = $sc } }
	foreach ($c in (Get-XmlChildren $text $props)) {
		if (@('ObjectBelonging', 'Name', 'Comment', 'ExtendedConfigurationObject') -ccontains $c.Local) { continue }
		$state = $states[$c.Local]
		if ($state -ceq 'Extended' -and $script:noOverrideProps -ccontains $c.Local) {
			$psEl = Get-PropertyStateEl $text $extEl $c.Local
			if ($psEl) {
				$ls = $text.LastIndexOf("`n", $psEl.Start) + 1
				$le = $psEl.End; if ($le -lt $text.Length -and $text[$le] -eq "`r") { $le++ }; if ($le -lt $text.Length -and $text[$le] -eq "`n") { $le++ }
				Add-ActEdit $ctx $row $ls $le '' "$($c.Local): override mode removed — not supported for this property (the platform drops it on dump, and the next load fails); compared as controlled"
			}
			$state = $null
		}
		# Переопределение типа платформа принимает только частями (MultiState, xr:ExtendValue); одиночный
		# Extended у Type она не применяет и сверяет тип как контролируемый (замер М13, 8.3.27)
		if ($state -ceq 'Extended' -and $c.Local -cne 'Type') { continue }
		if ($script:additiveProps -ccontains $c.Local) { continue }
		$sc = $srcKids[$c.Local]
		if (-not $sc) { continue }
		if ($script:controlledProps -cnotcontains $c.Local) {
			if ((Get-NormXml (Convert-RenamedRefs (Get-XmlOuter $text $c) $true)) -cne (Get-NormXml (Get-XmlOuter $srcText $sc))) {
				Add-ActNote $row "$($c.Local): differs from the source, not refreshed (not a known controlled property)" $false $true
			}
			continue
		}
		$modeTag = if ($state -ceq 'Notify') { ' (mode: Notify)' } else { '' }
		if ($c.Local -ceq 'Owners') {
			$srcItems = @((Get-XmlChildren $srcText $sc) | ForEach-Object { (Get-XmlInner $srcText $_).Trim() })
			$items = Get-XmlChildren $text $c
			$gone = @($items | Where-Object { $srcItems -cnotcontains (Convert-RenamedRefs (Get-XmlInner $text $_).Trim() $true) })
			if ($gone.Count -eq 0) { continue }
			$ind = Get-LineIndent $text $c.Start
			$kept = @($items | Where-Object { $srcItems -ccontains (Convert-RenamedRefs (Get-XmlInner $text $_).Trim() $true) })
			if ($kept.Count -eq 0) { $new = "<$($c.Name)/>" }
			else {
				$ci = Get-LineIndent $text $kept[0].Start
				$new = "<$($c.Name)>" + (($kept | ForEach-Object { $ctx.Eol + $ci + (Get-XmlOuter $text $_) }) -join '') + $ctx.Eol + $ind + "</$($c.Name)>"
			}
			$goneNames = ($gone | ForEach-Object { (Get-XmlInner $text $_).Trim() }) -join ', '
			Add-ActEdit $ctx $row $c.Start $c.End $new "Owners: removed $goneNames (not in the source)"
			continue
		}
		if ($c.Local -ceq 'Type') {
			$srcModel = Get-TypeModel $srcText $sc
			if ($state -ceq 'MultiState' -or $c.Attrs -match 'ExtendedProperty') {
				foreach ($part in (Get-XmlChildren $text $c)) {
					if ($part.Local -ceq 'CheckValue') { Sync-TypePart $ctx $row $part $srcText $srcModel 'Type (check part)' }
					elseif ($part.Local -ceq 'NotifyValue') { Sync-TypePart $ctx $row $part $srcText $srcModel 'Type (notify part)' }
				}
				continue
			}
			$model = Get-TypeModel $text $c
			$cmpModel = @{ Types = @($model.Types | ForEach-Object { Convert-RenamedRefs $_ $true }); Quals = $model.Quals }
			if (Test-TypeModelEqual $text $cmpModel $srcText $srcModel) { continue }
			$new = Convert-RenamedRefs (Set-FragmentIndent (Get-XmlOuter $srcText $sc) (Get-LineIndent $srcText $sc.Start) (Get-LineIndent $text $c.Start) $ctx.Eol) $false
			Add-ActEdit $ctx $row $c.Start $c.End $new "Type$($modeTag): $(Format-TypeSummary $text $model $null) -> $(Format-TypeSummary $srcText $srcModel $null)"
			# Новые ссылочные типы — оболочками, как при первом заимствовании (ниже 8.3.25 иначе «Неизвестное имя типа»)
			if (Test-EditAllowed) { $ctx.Shells.Add(@{ Row = $row; Xml = $new }) }
			continue
		}
		$extNorm = Get-NormXml (Convert-RenamedRefs (Get-XmlOuter $text $c) $true); $srcNorm = Get-NormXml (Get-XmlOuter $srcText $sc)
		if ($extNorm -ceq $srcNorm) { continue }
		$new = Convert-RenamedRefs (Set-FragmentIndent (Get-XmlOuter $srcText $sc) (Get-LineIndent $srcText $sc.Start) (Get-LineIndent $text $c.Start) $ctx.Eol) $false
		$was = (Get-XmlInner $text $c).Trim(); $now = (Get-XmlInner $srcText $sc).Trim()
		if ($was.Contains('<') -or $now.Contains('<')) { $was = '…'; $now = '(source value)' }
		Add-ActEdit $ctx $row $c.Start $c.End $new "$($c.Local)$($modeTag): $was -> $now"
		# Виды субконто — ссылка на ПВХ: он обязан быть в расширении (иначе «ВидыСубконто не совпадает»,
		# замер 8.3.27), как при первом заимствовании
		if ($c.Local -ceq 'ExtDimensionTypes' -and (Test-EditAllowed) -and $now -match '^(\w+)\.([^.]+)$') {
			$ctx.Shells.Add(@{ Row = $row; Ref = @{ TypeName = $Matches[1]; ObjName = $Matches[2] } })
		}
	}
}

# Связь заимствованного элемента: дописать отсутствующий ECO (данные своих реквизитов при этом целы — М3)
function Add-MissingLink($ctx, $row, $extEl, [string]$uuid) {
	$text = $ctx.Text
	$props = Get-XmlChild $text $extEl 'Properties'
	if (-not $props) { return }
	$anchor = Get-XmlChild $text $props 'Comment'
	if (-not $anchor) { $anchor = Get-XmlChild $text $props 'Name' }
	if (-not $anchor) { return }
	# Нулевой UUID (cfe-init без -ConfigPath) ни с чем не совпадает — заменяем значение на месте
	$zero = Get-XmlChild $text $props 'ExtendedConfigurationObject'
	if ($zero) {
		Add-ActEdit $ctx $row $zero.Start $zero.End "<ExtendedConfigurationObject>$uuid</ExtendedConfigurationObject>" "ExtendedConfigurationObject: zero link replaced ($uuid)"
		return
	}
	$ind = Get-LineIndent $text $anchor.Start
	Add-ActEdit $ctx $row $anchor.End $anchor.End ($ctx.Eol + $ind + "<ExtendedConfigurationObject>$uuid</ExtendedConfigurationObject>") "ExtendedConfigurationObject: link restored ($uuid)"
}

function Get-MdElementName([string]$text, $el) {
	$props = Get-XmlChild $text $el 'Properties'
	if (-not $props) { return $null }
	$n = Get-XmlChild $text $props 'Name'
	if ($n) { return (Get-XmlInner $text $n).Trim() }
	return $null
}

function Get-ElementLink([string]$text, $el) {
	$props = Get-XmlChild $text $el 'Properties'
	if (-not $props) { return $null }
	$e = Get-XmlChild $text $props 'ExtendedConfigurationObject'
	if ($e) {
		# Нулевой UUID — связи нет (след cfe-init без -ConfigPath), а не пересозданный объект
		$v = (Get-XmlInner $text $e).Trim()
		if ($v -ceq '00000000-0000-0000-0000-000000000000') { return $null }
		return $v
	}
	return $null
}

function Test-ElementAdopted([string]$text, $el) {
	$props = Get-XmlChild $text $el 'Properties'
	if (-not $props) { return $false }
	$ob = Get-XmlChild $text $props 'ObjectBelonging'
	return ($ob -and (Get-XmlInner $text $ob).Trim() -ceq 'Adopted')
}

# Начало файла источника: uuid и имя объекта (первый <Name> — имя самого объекта)
function Read-SourceHead([string]$file) {
	if ($script:srcHeadCache.ContainsKey($file)) { return $script:srcHeadCache[$file] }
	# Читаем порциями до первого </Name>: файл объекта бывает в мегабайты, а нужна только шапка
	$sr = New-Object System.IO.StreamReader($file, [System.Text.Encoding]::UTF8)
	$sb = New-Object System.Text.StringBuilder
	$buf = New-Object char[] 16384
	try {
		while (($k = $sr.Read($buf, 0, $buf.Length)) -gt 0) {
			$from = [Math]::Max(0, $sb.Length - 6)
			$sb.Append($buf, 0, $k) | Out-Null
			if ($sb.ToString($from, $sb.Length - $from).Contains('</Name>')) { break }
		}
	} finally { $sr.Close() }
	$text = $sb.ToString()
	$u = [regex]::Match($text, '<MetaDataObject[^>]*>\s*<\w+\s+uuid="([^"]+)"')
	$n = [regex]::Match($text, '<Name>([^<]*)</Name>')
	$h = @{ Uuid = $(if ($u.Success) { $u.Groups[1].Value.ToLowerInvariant() } else { '' }); Name = $(if ($n.Success) { $n.Groups[1].Value } else { '' }); File = $file }
	$script:srcHeadCache[$file] = $h
	return $h
}

# Связи заимствованных объектов вида в расширении: UUID источника → имена (больше одного — дубль). Строится
# один раз за запуск по состоянию до правок
$script:extLinkIndex = @{}
function Get-ExtLinkIndex([string]$typeName, [string]$dir = '') {
	if (-not $dir) { $dir = Join-Path $extDir $childTypeDirMap[$typeName] }
	$cacheKey = "$typeName|" + [System.IO.Path]::GetFullPath($dir)
	if ($script:extLinkIndex.ContainsKey($cacheKey)) { return $script:extLinkIndex[$cacheKey] }
	$idx = @{}
	if (Test-Path -LiteralPath $dir) {
		foreach ($f in (Get-ChildItem -LiteralPath $dir -Filter '*.xml' -File)) {
			if ($f.Extension -ne '.xml') { continue }
			$t = [System.IO.File]::ReadAllText($f.FullName)
			$root = Get-MdRoot $t
			if (-not $root -or -not (Test-ElementAdopted $t $root)) { continue }
			$l = Get-ElementLink $t $root
			if (-not $l) { continue }
			$l = $l.ToLowerInvariant()
			if (-not $idx.ContainsKey($l)) { $idx[$l] = @() }
			$idx[$l] += (Get-MdElementName $t $root)
		}
	}
	$script:extLinkIndex[$cacheKey] = $idx
	return $idx
}

# Вложенная подсистема: листа нет, источник есть — ищем заимствованную под прежним именем по ECO.
# Сначала среди братьев; нашли где-то под другим родителем — отказ (перенос не поддерживаем).
function Resolve-NestedItemByLink([string]$item, $pi) {
	$loc = Get-SubsystemLocation $pi.Hierarchy
	if (Test-Path -LiteralPath $loc.ExtFile) { return $item }
	if (-not (Test-Path -LiteralPath $loc.SrcFile)) { return $item }
	$uuid = (Read-SourceHead $loc.SrcFile).Uuid
	if (-not $uuid) { return $item }
	$names = @((Get-ExtLinkIndex 'Subsystem' $loc.Dir)[$uuid] | Where-Object { $_ })
	if ($names.Count -gt 1) {
		$lst = [string]::Join(', ', @($names | ForEach-Object { 'Subsystem.' + (($pi.Hierarchy[0..($pi.Hierarchy.Count - 2)] + $_) -join '.Subsystem.') }))
		Write-Error "$($loc.Display): the extension already has several borrowed subsystems bound to this source object ($lst) — the platform does not load such an extension; ask the user which one is extra and remove it by hand. Extension not changed"
		exit 1
	}
	if ($names.Count -eq 1 -and $names[0] -ine $pi.ObjName) {
		$newChain = @($pi.Hierarchy[0..($pi.Hierarchy.Count - 2)]) + $names[0]
		$newItem = 'Subsystem.' + ($newChain -join '.Subsystem.')
		Info "$($loc.Display) is borrowed as $newItem (renamed in the source)"
		return $newItem
	}
	$found = Find-ExtSubsystemByUuid $uuid (Join-Path $extDir 'Subsystems') @()
	if ($found) {
		Write-Error "$($loc.Display): the source object is already borrowed as $found under another parent; moving a subsystem between parents is not supported — run -Actualize without -Object or request the old path. Extension not changed"
		exit 1
	}
	return $item
}

# Элемент пакета назван именем источника, а в расширении он заимствован под прежним (источник его
# переименовал): тот же UUID связи. Возвращает элемент под именем расширения — актуализация переименует
# его вслед за источником, а не заимствует второй с той же связью (платформа такой не грузит, замер М15)
function Resolve-ItemByLink([string]$item) {
	$pi = Split-BorrowItem $item
	if ($pi.Error -or $pi.IsCommonForm) { return $item }
	if ($pi.IsNestedSubsystem) { return (Resolve-NestedItemByLink $item $pi) }
	$srcDir = Join-Path $cfgDir $pi.DirName
	if (-not (Test-ObjectAdopted $pi.TypeName $pi.ObjName)) {
		$sf = Join-Path $srcDir "$($pi.ObjName).xml"
		if (-not (Test-Path -LiteralPath $sf)) { return $item }
		$h = Read-SourceHead $sf
		$names = @((Get-ExtLinkIndex $pi.TypeName)[$h.Uuid] | Where-Object { $_ })
		if ($names.Count -gt 1) {
			# Дубль уже есть — ещё одна копия с той же связью только усугубит
			Write-Error "$($pi.TypeName).$($pi.ObjName): the extension already has several borrowed objects bound to this source object ($(($names | ForEach-Object { "$($pi.TypeName).$_" }) -join ', ')) — the platform does not load such an extension; ask the user which one is extra and remove it by hand. Extension not changed"
			exit 1
		}
		if ($names.Count -ne 1) { return $item }
		Info "$($pi.TypeName).$($pi.ObjName) is borrowed as $($pi.TypeName).$($names[0]) (renamed in the source)"
		$item = $item -replace ('^([^.]+)\.' + [regex]::Escape($pi.ObjName) + '(?=\.|$)'), ('$1.' + $names[0].Replace('$', '$$'))
		$pi = Split-BorrowItem $item
	}
	if ($pi.SubKind -and -not (Test-SubBorrowed $pi)) {
		$ext = [System.IO.File]::ReadAllText((Join-Path (Join-Path $extDir $pi.DirName) "$($pi.ObjName).xml"))
		# Объект источника — по связи объекта расширения (его тоже могли переименовать), иначе по имени
		$sf = Join-Path $srcDir "$($pi.ObjName).xml"
		$ol = Get-ElementLink $ext (Get-MdRoot $ext)
		if ($ol) { $hs = (Get-SourceUuidIndex $srcDir)[$ol.ToLowerInvariant()]; if ($hs) { $sf = $hs.File } }
		if (-not (Test-Path -LiteralPath $sf)) { return $item }
		$st = [System.IO.File]::ReadAllText($sf)
		$sEl = $null
		foreach ($sc in (Get-XmlChildren $st (Get-XmlChild $st (Get-MdRoot $st) 'ChildObjects'))) {
			if ($sc.Local -ceq $pi.SubKind -and (Get-MdElementName $st $sc) -ceq $pi.SubName) { $sEl = $sc; break }
		}
		if (-not $sEl) { return $item }
		$su = (Get-XmlAttr $sEl 'uuid')
		if (-not $su) { return $item }
		foreach ($ec in (Get-XmlChildren $ext (Get-XmlChild $ext (Get-MdRoot $ext) 'ChildObjects'))) {
			if ($ec.Local -cne $pi.SubKind -or -not (Get-XmlChild $ext $ec 'Properties') -or -not (Test-ElementAdopted $ext $ec)) { continue }
			$el = Get-ElementLink $ext $ec
			if ($el -and $el.ToLowerInvariant() -eq $su.ToLowerInvariant()) {
				$en = Get-MdElementName $ext $ec
				Info "$($pi.TypeName).$($pi.ObjName).$($pi.SubKind).$($pi.SubName) is borrowed as $($pi.SubKind) $en (renamed in the source)"
				$item = "$($pi.TypeName).$($pi.ObjName).$($pi.SubKind).$en"
				if ($pi.ColName) { $item += ".Attribute.$($pi.ColName)" }
				break
			}
		}
	}
	# Форма: заимствована под прежним именем (переименована в источнике) — та же связь
	if ($pi.FormName -and (Test-ObjectAdopted $pi.TypeName $pi.ObjName) -and -not (Test-FormBorrowed $pi)) {
		$ext = [System.IO.File]::ReadAllText((Join-Path (Join-Path $extDir $pi.DirName) "$($pi.ObjName).xml"))
		$srcObj = $pi.ObjName
		$ol = Get-ElementLink $ext (Get-MdRoot $ext)
		if ($ol) { $hs = (Get-SourceUuidIndex $srcDir)[$ol.ToLowerInvariant()]; if ($hs) { $srcObj = $hs.Name } }
		$sff = Join-Path (Join-Path (Join-Path $srcDir $srcObj) "Forms") "$($pi.FormName).xml"
		$extForms = Join-Path (Join-Path (Join-Path $extDir $pi.DirName) $pi.ObjName) "Forms"
		if ((Test-Path -LiteralPath $sff) -and (Test-Path -LiteralPath $extForms)) {
			$fu = (Read-SourceHead $sff).Uuid
			foreach ($ef in (Get-ChildItem -LiteralPath $extForms -Filter '*.xml' -File)) {
				if ($ef.Extension -ne '.xml') { continue }
				$et = [System.IO.File]::ReadAllText($ef.FullName)
				$el = Get-ElementLink $et (Get-MdRoot $et)
				if ($fu -and $el -and $el.ToLowerInvariant() -eq $fu) {
					$en = Get-MdElementName $et (Get-MdRoot $et)
					Info "$($pi.TypeName).$($pi.ObjName).Form.$($pi.FormName) is borrowed as form $en (renamed in the source)"
					$item = "$($pi.TypeName).$($pi.ObjName).Form.$en"
					break
				}
			}
		}
	}
	return $item
}

function Get-SourceUuidIndex([string]$dir) {
	if ($script:srcUuidIndex.ContainsKey($dir)) { return $script:srcUuidIndex[$dir] }
	$idx = @{}
	if (Test-Path -LiteralPath $dir) {
		foreach ($f in (Get-ChildItem -LiteralPath $dir -Filter '*.xml' -File)) {
			if ($f.Extension -ne '.xml') { continue }
			$h = Read-SourceHead $f.FullName
			if ($h.Uuid -and -not $idx.ContainsKey($h.Uuid)) { $idx[$h.Uuid] = $h }
		}
	}
	$script:srcUuidIndex[$dir] = $idx
	return $idx
}

# Чей это объект в источнике: по ECO и по имени. Kind: Match | NoLink (ECO нет, имя есть) |
# Renamed (ECO под другим именем) | Replaced (по ECO нет, тёзка с другим UUID) | Missing
function Resolve-FileIdentity([string]$srcDir, [string]$name, [string]$link) {
	$byName = $null
	$f = Join-Path $srcDir "$name.xml"
	if (Test-Path -LiteralPath $f -PathType Leaf) {
		$h = Read-SourceHead $f
		if ($h.Name -ceq $name) { $byName = $h }
	}
	$link = if ($link) { $link.ToLowerInvariant() } else { '' }
	if (-not $link) {
		if ($byName) { return @{ Kind = 'NoLink'; Src = $byName } }
		return @{ Kind = 'Missing' }
	}
	if ($byName -and $byName.Uuid -eq $link) { return @{ Kind = 'Match'; Src = $byName } }
	$idx = Get-SourceUuidIndex $srcDir
	if ($idx.ContainsKey($link)) { return @{ Kind = 'Renamed'; Src = $idx[$link] } }
	if ($byName) { return @{ Kind = 'Replaced'; Src = $byName } }
	return @{ Kind = 'Missing' }
}

# То же для подобъекта — среди детей того же вида в элементе источника
function Resolve-ChildIdentity([string]$srcText, $srcParent, [string]$kind, [string]$name, [string]$link) {
	$co = Get-XmlChild $srcText $srcParent 'ChildObjects'
	$byName = $null; $byLink = $null
	$link = if ($link) { $link.ToLowerInvariant() } else { '' }
	foreach ($c in (Get-XmlChildren $srcText $co)) {
		if ($c.Local -cne $kind) { continue }
		$u = (Get-XmlAttr $c 'uuid'); $u = if ($u) { $u.ToLowerInvariant() } else { '' }
		$n = Get-MdElementName $srcText $c
		if ($link -and $u -eq $link) { $byLink = @{ El = $c; Name = $n; Uuid = $u } }
		if ($n -ceq $name) { $byName = @{ El = $c; Name = $n; Uuid = $u } }
	}
	if (-not $link) { if ($byName) { return @{ Kind = 'NoLink'; Src = $byName } }; return @{ Kind = 'Missing' } }
	if ($byLink) {
		if ($byLink.Name -ceq $name) { return @{ Kind = 'Match'; Src = $byLink } }
		return @{ Kind = 'Renamed'; Src = $byLink }
	}
	if ($byName) { return @{ Kind = 'Replaced'; Src = $byName } }
	return @{ Kind = 'Missing' }
}

function Set-IdentityStatus($row, $id, [string]$oldName) {
	switch ($id.Kind) {
		'Replaced' {
			$row.Status = 'REPLACED'
			Add-ActNote $row "the source has an object with this name but another UUID ($($id.Src.Uuid)): it is a different object, the extension is not applied to it — not changed" $false
		}
		'Missing' {
			$row.Status = 'NOT FOUND'
			Add-ActNote $row "not found in the source by link or by name — not changed" $false
		}
	}
}

# Переименования одного уровня применяются ОДНИМ проходом по карте «старое → новое»: по очереди обмен
# именами (A ↔ B) вернул бы первое переименование вторым, и поле формы молча показало бы другой реквизит.
# Возвращают число замен по каждому старому имени.
function New-RenameRegexAlt($map) {
	return (@($map.Keys) | Sort-Object -Property Length -Descending | ForEach-Object { [regex]::Escape($_) }) -join '|'
}

# Сегменты путей к данным формы: <Основной>[.<ТЧ>].<Старое> → .<Новое> (DataPath*, Field, в форме и BaseForm)
function Rename-FormDataPaths([string]$formXml, [string]$prefixPath, $map) {
	$counts = @{}
	if (-not (Test-Path -LiteralPath $formXml)) { return $counts }
	$style = Detect-XmlStyle $formXml
	$text = [System.IO.File]::ReadAllText($formXml)
	$main = [regex]::Match($text, '<Attribute name="([^"]+)"[^>]*>(?:(?!</Attribute>).)*?<MainAttribute>true</MainAttribute>', 'Singleline')
	if (-not $main.Success) { return $counts }
	$pre = [regex]::Escape($main.Groups[1].Value + $prefixPath + '.')
	$re = [regex]('(<(?:\w*DataPath|Field)>~?' + $pre + ')(' + (New-RenameRegexAlt $map) + ')(?=[.<])')
	$n = $re.Replace($text, { param($m) $o = $m.Groups[2].Value; $counts[$o] = 1 + [int]$counts[$o]; $m.Groups[1].Value + $map[$o] })
	if ($counts.Count -gt 0) { [System.IO.File]::WriteAllText($formXml, $n, (Get-StyleEncoding $style)) }
	return $counts
}

# Ссылки на переименованный подобъект в XML расширения — MDObjectRef вида Enum.X.EnumValue.Старое,
# Catalog.X.Attribute.Старое (параметры выбора форм, права ролей, поля блокировки). Configuration.xml
# пишется в конце из $script:xmlDoc — подобъектов в нём нет.
function Rename-SubObjectRefs([string]$refPath, $map) {
	$counts = @{}
	$re = [regex]('(?<![\w.])(' + [regex]::Escape("$refPath.") + ')(' + (New-RenameRegexAlt $map) + ')(?![\wА-Яа-яЁё])')
	$cfgLong = (Get-Item -LiteralPath $extResolvedPath).FullName
	foreach ($f in (Get-ChildItem -LiteralPath $extDir -Recurse -File -Filter '*.xml')) {
		if ($f.FullName -eq $cfgLong) { continue }
		$t = [System.IO.File]::ReadAllText($f.FullName)
		if (-not $re.IsMatch($t)) { continue }
		$n = $re.Replace($t, { param($m) $o = $m.Groups[2].Value; $counts[$o] = 1 + [int]$counts[$o]; $m.Groups[1].Value + $map[$o] })
		[System.IO.File]::WriteAllText($f.FullName, $n, (Get-StyleEncoding (Detect-XmlStyle $f.FullName)))
	}
	return $counts
}

# Оставшиеся упоминания старых имён в коде расширения — для ручной правки: модули целиком, в XML —
# только тексты запросов (<QueryText> динамического списка, <query> схемы компоновки); заголовки и
# имена элементов формы к ссылкам не относятся. Один проход по файлам на все имена.
function Find-NameMentions([string[]]$names) {
	$res = @{}
	foreach ($n in $names) { $res[$n] = @() }
	if ($names.Count -eq 0) { return $res }
	$alt = ($names | Sort-Object -Property Length -Descending | ForEach-Object { [regex]::Escape($_) }) -join '|'
	$re = New-Object System.Text.RegularExpressions.Regex(('(?<![\wА-Яа-яЁё])(?:' + $alt + ')(?![\wА-Яа-яЁё])'), 'IgnoreCase')
	# Get-ChildItem отдаёт длинные пути, а $extDir из Resolve-Path может быть коротким (NSHIRO~1)
	$base = (Get-Item -LiteralPath $extDir).FullName
	foreach ($f in (Get-ChildItem -LiteralPath $extDir -Recurse -File -Include '*.bsl', '*.xml')) {
		$rel = $f.FullName.Substring($base.Length).TrimStart('\', '/') -replace '\\', '/'
		$text = [System.IO.File]::ReadAllText($f.FullName)
		$hits = New-Object System.Collections.Generic.List[object]
		if ($f.Extension -ieq '.bsl') {
			foreach ($m in $re.Matches($text)) { $hits.Add(@($m.Value, $m.Index)) }
		} else {
			foreach ($q in [regex]::Matches($text, '(?s)<(QueryText|query)>(.*?)</\1>')) {
				foreach ($m in $re.Matches($q.Groups[2].Value)) { $hits.Add(@($m.Value, ($q.Groups[2].Index + $m.Index))) }
			}
		}
		foreach ($h in $hits) {
			$key = $names | Where-Object { $_ -ieq $h[0] } | Select-Object -First 1
			$loc = "${rel}:$($text.Substring(0, $h[1]).Split("`n").Count)"
			if ($res[$key] -notcontains $loc) { $res[$key] += $loc }
		}
	}
	return $res
}

# Упоминания ищутся в конце запуска — по итоговым файлам и путям, после всех переименований.
# Смена только регистра — не повод: имена в коде 1С регистронезависимы.
$script:pendingMentions = New-Object System.Collections.Generic.List[object]
# $takenBy — кем старое имя теперь занято в источнике (тёзка, обмен именами): код со старым именем
# скомпилируется и молча будет работать с другим объектом — упоминания становятся предупреждением
function Add-MentionsNote($row, [string]$old, [string]$new, [string]$takenBy = '') {
	if ($old -ieq $new) { return }
	$script:pendingMentions.Add(@{ Row = $row; Name = $old; TakenBy = $takenBy })
}

function Resolve-PendingMentions {
	if ($script:pendingMentions.Count -eq 0) { return }
	$found = Find-NameMentions @($script:pendingMentions | ForEach-Object { $_.Name } | Select-Object -Unique)
	foreach ($pm in $script:pendingMentions) {
		$m = @($found[$pm.Name])
		if ($m.Count -eq 0) { continue }
		$shown = ($m | Select-Object -First 10) -join ', '
		if ($m.Count -gt 10) { $shown += ", … ($($m.Count) total)" }
		if ($pm.TakenBy) {
			Add-ActNote $pm.Row "'$($pm.Name)' is still mentioned in the code, and in the source this name now belongs to another object ($($pm.TakenBy)) — the code would silently use it; fix by hand: $shown" $false
		} else {
			Add-ActNote $pm.Row "'$($pm.Name)' is still mentioned in the code — fix by hand: $shown" $false
		}
	}
	$script:pendingMentions.Clear()
}

# Переименование файла или каталога через временное имя: Move-Item в PS 5.1 не меняет регистр имени
function Move-PathViaTemp([string]$from, [string]$to) {
	$tmp = Join-Path (Split-Path $from -Parent) ("__rename_" + [guid]::NewGuid().ToString('N'))
	Move-Item -LiteralPath $from -Destination $tmp
	Move-Item -LiteralPath $tmp -Destination $to
}

# Переименование заимствованного объекта следом за источником (как «Переименовать, сохранив
# соответствие» Конфигуратора): файл и каталог, Name, ChildObjects расширения, имена GeneratedType,
# ссылки в XML расширения (cfg:CatalogRef.Old, Catalog.Old, …). Код и тексты запросов — не трогаем.
function Rename-BorrowedObject([string]$typeName, [string]$old, [string]$new, $row) {
	$dir = Join-Path $extDir $childTypeDirMap[$typeName]
	$newFile = Join-Path $dir "$new.xml"
	if ((Test-Path -LiteralPath $newFile) -and ($old -ine $new)) {
		# Обмен именами в источнике (A ↔ B): имя занято заимствованным объектом, который сам переименован
		# в источнике, — уводим его на временное имя, своё новое имя он получит в свою очередь
		$renamesMap = Get-ExtRenames
		$blockerTo = $renamesMap["$typeName.$new"]
		if (-not $blockerTo) {
			Add-ActNote $row "cannot rename: $typeName.$new already exists in the extension" $false
			return $false
		}
		$tmp = "__swap_" + [guid]::NewGuid().ToString('N').Substring(0, 8)
		Move-BorrowedObjectName $typeName $new $tmp
		if ($typeName -eq 'Subsystem') { Set-NestedRenamed "Subsystem.$new" "Subsystem.$tmp" }
		$renamesMap.Remove("$typeName.$new")
		$renamesMap["$typeName.$tmp"] = $blockerTo
		$script:objRenamed["$typeName.$new"] = $tmp
		$script:swapPending.Add(@{ TypeName = $typeName; Tmp = $tmp; Shown = $new })
	}
	Move-BorrowedObjectName $typeName $old $new
	if ($typeName -eq 'Subsystem') { Set-NestedRenamed "Subsystem.$old" "Subsystem.$new" }
	if ($null -ne $script:extRenames) { $script:extRenames.Remove("$typeName.$old") }
	$script:objRenamed["$typeName.$old"] = $new
	return $true
}

# Файлы, имена, ссылки в XML расширения и ChildObjects — от старого имени объекта к новому
$script:swapPending = New-Object System.Collections.Generic.List[object]
function Move-BorrowedObjectName([string]$typeName, [string]$old, [string]$new) {
	$dir = Join-Path $extDir $childTypeDirMap[$typeName]
	$oldFile = Join-Path $dir "$old.xml"; $newFile = Join-Path $dir "$new.xml"
	Move-PathViaTemp $oldFile $newFile
	$oldDir = Join-Path $dir $old
	if (Test-Path -LiteralPath $oldDir -PathType Container) { Move-PathViaTemp $oldDir (Join-Path $dir $new) }
	$prefixes = Get-TypeRefPrefixes $typeName
	$alt = ($prefixes | Sort-Object -Property Length -Descending | ForEach-Object { [regex]::Escape($_) }) -join '|'
	$re = [regex]('(?<![\w.])((?:' + $alt + ')\.)' + [regex]::Escape($old) + '(?![\wА-Яа-яЁё])')
	$cfgLong = (Get-Item -LiteralPath $extResolvedPath).FullName
	foreach ($f in (Get-ChildItem -LiteralPath $extDir -Recurse -File -Filter '*.xml')) {
		# Configuration.xml пишется в конце из $script:xmlDoc
		if ($f.FullName -eq $cfgLong) { continue }
		$t = [System.IO.File]::ReadAllText($f.FullName)
		$n = $re.Replace($t, '${1}' + $new.Replace('$', '$$'))
		if ($n -cne $t) {
			$style = Detect-XmlStyle $f.FullName
			[System.IO.File]::WriteAllText($f.FullName, $n, (Get-StyleEncoding $style))
		}
	}
	# Имя самого объекта — первый <Name> в его Properties
	$t = [System.IO.File]::ReadAllText($newFile)
	$n = ([regex]('(<Properties>\s*(?:<ObjectBelonging>[^<]*</ObjectBelonging>\s*)?<Name>)' + [regex]::Escape($old) + '(</Name>)')).Replace($t, '${1}' + $new.Replace('$', '$$') + '${2}', 1)
	[System.IO.File]::WriteAllText($newFile, $n, (Get-StyleEncoding (Detect-XmlStyle $newFile)))
	# ChildObjects расширения — Configuration.xml пишется в конце из $script:xmlDoc
	foreach ($child in @($script:childObjsEl.ChildNodes)) {
		if ($child.NodeType -eq 'Element' -and $child.LocalName -eq $typeName -and $child.InnerText -ceq $old) {
			$prev = $child.PreviousSibling
			if ($prev -and ($prev.NodeType -eq 'Whitespace' -or $prev.NodeType -eq 'SignificantWhitespace')) { $script:childObjsEl.RemoveChild($prev) | Out-Null }
			$script:childObjsEl.RemoveChild($child) | Out-Null
		}
	}
	Add-ToChildObjects $typeName $new
	if ($typeName -eq 'Subsystem') { $script:extSubsystemLinkIndex = $null }
}

# Переименование вложенной подсистемы: файл, каталог с её детьми, Name, регистрация в родителе,
# полные display-пути в XML расширения (SubsystemsOrder и потомки)
function Move-NestedSubsystemName($loc, [string]$old, [string]$new) {
	$oldFile = Join-Path $loc.Dir "$old.xml"; $newFile = Join-Path $loc.Dir "$new.xml"
	Move-PathViaTemp $oldFile $newFile
	$oldDir = Join-Path $loc.Dir $old
	if (Test-Path -LiteralPath $oldDir -PathType Container) { Move-PathViaTemp $oldDir (Join-Path $loc.Dir $new) }
	$parentChain = @($loc.ParentHierarchy)
	$oldDisplay = 'Subsystem.' + ((@($parentChain) + $old) -join '.Subsystem.')
	$newDisplay = 'Subsystem.' + ((@($parentChain) + $new) -join '.Subsystem.')
	$re = [regex]::new(('(?<![\w.])' + [regex]::Escape($oldDisplay) + '(?![\wА-Яа-яЁё])'), [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
	$cfgLong = (Get-Item -LiteralPath $extResolvedPath).FullName
	foreach ($f in (Get-ChildItem -LiteralPath $extDir -Recurse -File -Filter '*.xml')) {
		if ($f.FullName -eq $cfgLong) { continue }
		$t = [System.IO.File]::ReadAllText($f.FullName)
		$n = $re.Replace($t, { param($m) $newDisplay })
		if ($n -cne $t) { [System.IO.File]::WriteAllText($f.FullName, $n, (Get-StyleEncoding (Detect-XmlStyle $f.FullName))) }
	}
	$t = [System.IO.File]::ReadAllText($newFile)
	$n = ([regex]('(<Properties>\s*(?:<ObjectBelonging>[^<]*</ObjectBelonging>\s*)?<Name>)' + [regex]::Escape($old) + '(</Name>)')).Replace($t, '${1}' + $new.Replace('$', '$$') + '${2}', 1)
	[System.IO.File]::WriteAllText($newFile, $n, (Get-StyleEncoding (Detect-XmlStyle $newFile)))
	if ($loc.ParentFile) { Rename-ChildInSubsystem $loc.ParentFile $old $new }
	$script:extSubsystemLinkIndex = $null
}

function Rename-NestedSubsystem($loc, [string]$newName, $row, [string]$shownDisplay = '') {
	$old = $loc.ObjName
	if (-not $shownDisplay) { $shownDisplay = $loc.Display }
	$newFile = Join-Path $loc.Dir "$newName.xml"
	if ((Test-Path -LiteralPath $newFile) -and ($old -ine $newName)) {
		$t = [System.IO.File]::ReadAllText($newFile)
		$link = Get-ElementLink $t (Get-MdRoot $t)
		$tid = Resolve-FileIdentity $loc.SrcDir $newName $link
		if ($tid.Kind -ne 'Renamed') {
			Add-ActNote $row "cannot rename: $($loc.Display) — $newName already exists in the extension" $false
			return $null
		}
		$tmp = "__swap_" + [guid]::NewGuid().ToString('N').Substring(0, 8)
		$targetLoc = Get-SubsystemLocation (@($loc.ParentHierarchy) + $newName)
		Move-NestedSubsystemName $targetLoc $newName $tmp
		$tmpLoc = Get-SubsystemLocation (@($loc.ParentHierarchy) + $tmp)
		Set-NestedRenamed $targetLoc.Display $tmpLoc.Display
		$script:swapPending.Add(@{ TypeName = 'Subsystem'; Tmp = $tmp; Hierarchy = $tmpLoc.Chain; Shown = $newName; ShownDisplay = $targetLoc.Display })
	}
	Move-NestedSubsystemName $loc $old $newName
	$newLoc = Get-SubsystemLocation (@($loc.ParentHierarchy) + $newName)
	Set-NestedRenamed $loc.Display $newLoc.Display
	Add-ActNote $row "renamed: $shownDisplay -> $($newLoc.Display) (files, parent ChildObjects, references in the extension XML)" $true
	return $newLoc
}

# Заимствованная форма против формы источника. Своей пересборки на этом этапе нет: в рантайме
# платформа сама сливает BaseForm / форму расширения / текущую форму источника (замер М1), поэтому
# Form.xml не переписываем, а сообщаем, что поменялось, и где правка расширения столкнётся с источником.
# Сравнивается заготовка: текущая форма источника проходит тот же путь, что при заимствовании
# (Borrow-Form -RenderOnly), и её BaseForm сверяется с BaseForm расширения. Связи параметров выбора
# зависят от состава заимствованных реквизитов — их не сравниваем.
$script:formIgnoredTags = @('ChildItems', 'Events', 'ChoiceParameterLinks', 'TypeLink')
function Get-FormElementFlat([string]$text, $el) {
	$sb = New-Object System.Text.StringBuilder
	$sb.Append($el.Local + ' ' + ([regex]::Replace($el.Attrs, '\s+', ' ')).Trim()) | Out-Null
	foreach ($c in (Get-XmlChildren $text $el)) {
		if ($script:formIgnoredTags -ccontains $c.Local) { continue }
		if (Get-XmlAttr $c 'name') { continue }
		$sb.Append('|' + (Get-NormXml (Get-XmlOuter $text $c))) | Out-Null
	}
	# Тильда у путей динамического списка ставится после заимствования (шаг 14c)
	return ($sb.ToString() -replace '(<(?:\w*DataPath|Field)>)~', '$1')
}

function Add-FormElementsFlat([string]$text, $el, $map) {
	foreach ($c in (Get-XmlChildren $text $el)) {
		if (@('Events', 'Attributes', 'Commands', 'Parameters', 'CommandInterface', 'BaseForm') -ccontains $c.Local) { continue }
		$n = Get-XmlAttr $c 'name'
		if ($n) { $map[$n] = Get-FormElementFlat $text $c }
		Add-FormElementsFlat $text $c $map
	}
}

function Get-FormFlatMap([string]$text, $formEl) {
	$map = New-Object System.Collections.Hashtable ([System.StringComparer]::Ordinal)
	$own = New-Object System.Text.StringBuilder
	foreach ($c in (Get-XmlChildren $text $formEl)) {
		if (@('AutoCommandBar', 'ChildItems') -ccontains $c.Local) { Add-FormElementsFlat $text $c $map; continue }
		if (@('Events', 'Attributes', 'Commands', 'Parameters', 'CommandInterface', 'BaseForm') -ccontains $c.Local) { continue }
		if ($script:formAttributeRefProps -ccontains $c.Local) { continue }
		$own.Append('|' + (Get-NormXml (Get-XmlOuter $text $c))) | Out-Null
	}
	$map['(form properties)'] = $own.ToString()
	return $map
}

function Compare-BorrowedForm($row, [string]$extFormXml, [string]$typeName, [string]$srcObjName, [string]$srcFormName, [string]$srcFormXml) {
	if (-not (Test-Path -LiteralPath $extFormXml) -or -not (Test-Path -LiteralPath $srcFormXml)) { return }
	$eText = [System.IO.File]::ReadAllText($extFormXml)
	$eForm = Get-XmlElementAt $eText ([regex]::Match($eText, '<Form[\s>]').Index)
	if (-not $eForm) { return }
	$base = Get-XmlChild $eText $eForm 'BaseForm'
	if (-not $base) { return }
	$hasMain = (Get-XmlOuter $eText $base) -match '<MainAttribute>true</MainAttribute>'
	$sText = Borrow-Form $typeName $srcObjName $srcFormName -BorrowMainAttr:$hasMain -RenderOnly
	$sForm = Get-XmlElementAt $sText ([regex]::Match($sText, '<Form[\s>]').Index)
	$sBase = if ($sForm) { Get-XmlChild $sText $sForm 'BaseForm' } else { $null }
	if (-not $sBase) { return }
	$old = Get-FormFlatMap $eText $base
	$new = Get-FormFlatMap $sText $sBase
	$mine = Get-FormFlatMap $eText $eForm
	$added = @($new.Keys | Where-Object { -not $old.ContainsKey($_) } | Sort-Object)
	$removed = @($old.Keys | Where-Object { -not $new.ContainsKey($_) } | Sort-Object)
	$changed = @($old.Keys | Where-Object { $new.ContainsKey($_) -and $old[$_] -cne $new[$_] } | Sort-Object)
	if ($added.Count + $removed.Count + $changed.Count -eq 0) { return }
	$row.Status = 'FORM CHANGED IN SOURCE'
	$fmt = { param($a) $s = ($a | Select-Object -First 5) -join ', '; if ($a.Count -gt 5) { $s += ", … ($($a.Count))" }; $s }
	if ($added.Count) { Add-ActNote $row "added in the source: $(& $fmt $added)" $false }
	if ($removed.Count) { Add-ActNote $row "removed in the source: $(& $fmt $removed)" $false }
	if ($changed.Count) { Add-ActNote $row "changed in the source: $(& $fmt $changed)" $false }
	foreach ($k in ($changed + $removed)) {
		if (-not $mine.ContainsKey($k) -or $mine[$k] -ceq $old[$k]) { continue }
		if ($new.ContainsKey($k)) { Add-ActNote $row "conflict: $k is edited by the extension and changed in the source — at runtime the extension value wins, the source change is lost" $false }
		else { Add-ActNote $row "conflict: $k is edited by the extension and removed in the source — at runtime the extension edit is lost" $false }
	}
	Add-ActNote $row "Form.xml is kept as is: the platform merges the source changes at runtime" $false
}

# Заимствованная форма объекта: связь с формой источника и сравнение содержимого
function Actualize-BorrowedForm($objCtx, [string]$typeName, [string]$objName, [string]$formName, [string]$srcObjName) {
	$dirName = $childTypeDirMap[$typeName]
	$row = New-ActRow "$typeName.$objName.Form.$formName"
	$metaFile = Join-Path (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms") "$formName.xml"
	if (-not (Test-Path -LiteralPath $metaFile)) {
		$row.Status = 'NOT FOUND'
		Add-ActNote $row "the form is listed in the object, but its file $dirName/$objName/Forms/$formName.xml is missing in the extension — not changed" $false
		return
	}
	$mText = [System.IO.File]::ReadAllText($metaFile)
	$mRoot = Get-MdRoot $mText
	if (-not $mRoot -or -not (Test-ElementAdopted $mText $mRoot)) { $script:actRows.Remove($row) | Out-Null; return }
	$srcFormsDir = Join-Path (Join-Path (Join-Path $cfgDir $dirName) $srcObjName) "Forms"
	$id = Resolve-FileIdentity $srcFormsDir $formName (Get-ElementLink $mText $mRoot)
	Set-IdentityStatus $row $id $formName
	if ($id.Kind -eq 'Replaced' -or $id.Kind -eq 'Missing') { return }
	$srcFormName = $id.Src.Name
	if ($id.Kind -eq 'NoLink') {
		$mCtx = @{ Text = $mText; Edits = (New-Object System.Collections.Generic.List[object]); Eol = (Get-TextEol $mText) }
		Add-MissingLink $mCtx $row $mRoot $id.Src.Uuid
		if ($mCtx.Edits.Count -gt 0) {
			$style = Detect-XmlStyle $metaFile
			[System.IO.File]::WriteAllText($metaFile, (Apply-TextEdits $mText $mCtx.Edits), (Get-StyleEncoding $style))
		}
	}
	$extFormXml = Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms") $formName) "Ext/Form.xml"
	$srcFormXml = Join-Path (Join-Path $srcFormsDir $srcFormName) "Ext/Form.xml"
	if ($id.Kind -eq 'Renamed') {
		$row.Status = 'RENAMED'
		$fDir = Split-Path $metaFile -Parent
		if ((Test-EditAllowed) -and ($formName -ine $srcFormName) -and (Test-Path -LiteralPath (Join-Path $fDir "$srcFormName.xml"))) {
			Add-ActNote $row "cannot rename: form $srcFormName already exists in the extension" $false
		} elseif (Test-EditAllowed) {
			$t = [System.IO.File]::ReadAllText($metaFile)
			# count — только у экземпляра Regex: статический Replace четвёртым аргументом ждёт RegexOptions
			$t = [regex]::new('(<Name>)' + [regex]::Escape($formName) + '(</Name>)').Replace($t, '${1}' + $srcFormName.Replace('$', '$$') + '${2}', 1)
			[System.IO.File]::WriteAllText($metaFile, $t, (Get-StyleEncoding (Detect-XmlStyle $metaFile)))
			Move-PathViaTemp $metaFile (Join-Path $fDir "$srcFormName.xml")
			if (Test-Path -LiteralPath (Join-Path $fDir $formName)) { Move-PathViaTemp (Join-Path $fDir $formName) (Join-Path $fDir $srcFormName) }
			$extFormXml = Join-Path (Join-Path $fDir $srcFormName) "Ext/Form.xml"
			# Регистрация формы в ChildObjects владельца — правкой его текста
			$reg = [regex]::Match($objCtx.Text, '<Form>' + [regex]::Escape($formName) + '</Form>')
			if ($reg.Success) { $objCtx.Edits.Add(@{ Start = $reg.Index; End = $reg.Index + $reg.Length; Text = "<Form>$srcFormName</Form>" }) }
			Add-ActNote $row "renamed: $formName -> $srcFormName" $true
			Add-MentionsNote $row $formName $srcFormName
			# Ссылки Catalog.X.Form.Old в XML расширения — после записи файла владельца (его текст ещё правится)
			$objCtx.FormRenames[$formName] = $srcFormName
			$script:formRenamed["$typeName.$objName.$formName"] = $srcFormName
		} else {
			Add-ActNote $row "renamed in the source: $formName -> $srcFormName" $false
		}
	}
	Compare-BorrowedForm $row $extFormXml $typeName $srcObjName $srcFormName $srcFormXml
}

# Заимствованные подобъекты одного уровня (реквизиты, ТЧ, измерения…) против источника.
# $only — @{ Kind; Name } (один подобъект) или $null (все); $colOnly — одна колонка ТЧ из $only.
# $refPrefix — путь элемента в ссылках MDObjectRef (Catalog.X / Catalog.X.TabularSection.ТЧ) по именам, какие
# будут в расширении: по нему переименованный подобъект ищется в XML расширения.
function Sync-AdoptedChildren($ctx, $extParent, [string]$srcText, $srcParent, [string]$pathPrefix, [string]$formPrefix, $only, $colOnly, $renames, [string]$refPrefix) {
	$text = $ctx.Text
	$co = Get-XmlChild $text $extParent 'ChildObjects'
	# Связи заимствованных подобъектов этого уровня: одна связь у двух — дубль (замер М15)
	$linkCount = @{}
	foreach ($c in (Get-XmlChildren $text $co)) {
		if (-not (Get-XmlChild $text $c 'Properties') -or -not (Test-ElementAdopted $text $c)) { continue }
		$l = Get-ElementLink $text $c
		if ($l) { $k = "$($c.Local)|$($l.ToLowerInvariant())"; $linkCount[$k] = 1 + [int]$linkCount[$k] }
	}
	foreach ($c in (Get-XmlChildren $text $co)) {
		# Значения перечисления заимствуются вместе с формой (параметры выбора) — сверяются так же
		if (-not ($script:childObjectKinds -ccontains $c.Local -or $c.Local -ceq 'TabularSection' -or $c.Local -ceq 'EnumValue')) { continue }
		if (-not (Test-ElementAdopted $text $c)) {
			# Собственный подобъект, одноимённый (без учёта регистра) с подобъектом источника того же вида:
			# платформа не обновит базу («Уже существует объект с именем …», замер М14). Переименовать своё —
			# решение человека: у него данные
			if (-not $only) {
				$own = Get-MdElementName $text $c
				foreach ($sc in (Get-XmlChildren $srcText (Get-XmlChild $srcText $srcParent 'ChildObjects'))) {
					if ($sc.Local -cne $c.Local) { continue }
					$sn = Get-MdElementName $srcText $sc
					if ($sn -ine $own) { continue }
					$cr = New-ActRow "$pathPrefix.$($c.Local).$own"
					$cr.Status = 'NAME CONFLICT'
					Add-ActNote $cr "own $($c.Local): the source now has a $($c.Local) with this name ($sn) — the platform does not update the database («Уже существует объект с именем …»); rename the own $($c.Local) by hand" $false
					break
				}
			}
			continue
		}
		$name = Get-MdElementName $text $c
		if ($only -and -not ($c.Local -ceq $only.Kind -and $name -ceq $only.Name)) { continue }
		$isTs = $c.Local -ceq 'TabularSection'
		# ТЧ ради одной колонки в отчёт сама не идёт — только если её нет в источнике
		$inScope = -not ($isTs -and $colOnly)
		$cLink = Get-ElementLink $text $c
		if ($cLink -and $linkCount["$($c.Local)|$($cLink.ToLowerInvariant())"] -gt 1) {
			$row = New-ActRow "$pathPrefix.$($c.Local).$name"
			$row.Status = 'DUPLICATE LINK'
			Add-ActNote $row "another borrowed $($c.Local) of this object is bound to the same source $($c.Local) — the platform does not load the extension; remove the extra one by hand (both may hold data)" $false
			continue
		}
		$id = Resolve-ChildIdentity $srcText $srcParent $c.Local $name $cLink
		$row = $null
		if ($inScope -or $id.Kind -eq 'Replaced' -or $id.Kind -eq 'Missing') {
			$row = New-ActRow "$pathPrefix.$($c.Local).$name"
			Set-IdentityStatus $row $id $name
		}
		if ($id.Kind -eq 'Replaced' -or $id.Kind -eq 'Missing') { continue }
		if ($inScope) {
			if ($id.Kind -eq 'NoLink') { Add-MissingLink $ctx $row $c $id.Src.Uuid }
			if ($id.Kind -eq 'Renamed') {
				$row.Status = 'RENAMED'
				$props = Get-XmlChild $text $c 'Properties'
				$nEl = Get-XmlChild $text $props 'Name'
				$newName = $id.Src.Name
				$ok = Test-EditAllowed
				if ($ok) {
					$ctx.Edits.Add(@{ Start = $nEl.Start; End = $nEl.End; Text = "<Name>$newName</Name>" })
					# Старое имя в источнике занято другим подобъектом того же вида (тёзка, обмен именами)?
					$taken = ''
					foreach ($sc in (Get-XmlChildren $srcText (Get-XmlChild $srcText $srcParent 'ChildObjects'))) {
						if ($sc.Local -ceq $c.Local -and (Get-MdElementName $srcText $sc) -ceq $name) { $taken = "another $($c.Local) $name of this object"; break }
					}
					$renames.Add(@{ Prefix = $formPrefix; Old = $name; New = $newName; Row = $row; RefPath = "$refPrefix.$($c.Local)"; TakenBy = $taken })
					$script:subRenamed["$pathPrefix.$($c.Local).$name"] = $newName
				}
				Add-ActNote $row $(if ($ok) { "renamed: $name -> $newName" } else { "renamed in the source: $name -> $newName" }) $ok
			}
			Sync-AdoptedProperties $ctx $row $c $srcText $id.Src.El
		}
		if ($isTs) {
			$nested = if ($colOnly) { @{ Kind = 'Attribute'; Name = $colOnly } } else { $null }
			# Пути колонок в формах — по имени ТЧ, какое будет в расширении: новое, если ТЧ переименована здесь же
			$tsPathName = if ($inScope -and $id.Kind -eq 'Renamed' -and (Test-EditAllowed)) { $id.Src.Name } else { $name }
			Sync-AdoptedChildren $ctx $c $srcText $id.Src.El "$pathPrefix.TabularSection.$name" "$formPrefix.$tsPathName" $nested $null $renames "$refPrefix.TabularSection.$tsPathName"
		}
	}
}

# UUID заимствованных подобъектов объекта (реквизиты, ТЧ и их колонки, значения перечисления…)
function Get-AdoptedChildLinks([string]$text, $el) {
	$res = @()
	foreach ($c in (Get-XmlChildren $text (Get-XmlChild $text $el 'ChildObjects'))) {
		if (-not (Get-XmlChild $text $c 'Properties')) { continue }
		if (Test-ElementAdopted $text $c) {
			$l = Get-ElementLink $text $c
			if ($l) { $res += $l.ToLowerInvariant() }
		}
		$res += @(Get-AdoptedChildLinks $text $c)
	}
	return $res
}

# Связи у объекта нет — по имени нельзя отличить переименование с тёзкой от того же объекта. Подсказка —
# заимствованные подобъекты: их ECO указывают, в каком объекте источника они теперь (замер М14: по имени
# расширение привязалось к тёзке, а данные своих реквизитов остались у переименованного объекта).
function Resolve-IdentityByChildren($id, [string]$srcDir, [string]$text, $root, $row) {
	$links = @(Get-AdoptedChildLinks $text $root | Select-Object -Unique)
	if ($links.Count -eq 0) {
		if ($id.Kind -eq 'NoLink') { Add-ActNote $row "the link is restored by name: if the source object was renamed and a new one was created under this name, the extension now refers to the new one — check" $false $true }
		return $id
	}
	# Частый случай — подобъекты там же, в файле с этим именем: он один и читается без индекса каталога
	if ($id.Kind -eq 'NoLink') {
		$ft = [System.IO.File]::ReadAllText($id.Src.File).ToLowerInvariant()
		foreach ($u in $links) { if ($ft.Contains("uuid=`"$u`"")) { return $id } }
	}
	$idx = Get-SourceChildUuidIndex $srcDir
	$files = @($links | ForEach-Object { $idx[$_] } | Where-Object { $_ } | Select-Object -Unique)
	# Каталог один — сравниваем по имени файла (пути бывают в короткой и длинной форме)
	$own = if ($id.Src) { [System.IO.Path]::GetFileName($id.Src.File) } else { '' }
	if ($id.Kind -eq 'NoLink' -and (@($files | ForEach-Object { [System.IO.Path]::GetFileName($_) }) -contains $own)) { return $id }
	foreach ($f in $files) {
		if ($own -and [System.IO.Path]::GetFileName($f) -eq $own) { continue }
		$h = Read-SourceHead $f
		Add-ActNote $row "no link in the extension; the borrowed sub-objects are found in $($h.Name) of the source — the object was renamed there" $false $true
		return @{ Kind = 'Renamed'; Src = $h }
	}
	return $id
}

# UUID подобъектов источника → файл объекта; по каталогу вида один раз за запуск (объектов без связи
# бывает много — выгрузка без ECO целиком, ПР #138)
$script:srcChildUuidIndex = @{}
function Get-SourceChildUuidIndex([string]$dir) {
	if ($script:srcChildUuidIndex.ContainsKey($dir)) { return $script:srcChildUuidIndex[$dir] }
	$idx = @{}
	if (Test-Path -LiteralPath $dir) {
		foreach ($f in (Get-ChildItem -LiteralPath $dir -Filter '*.xml' -File)) {
			if ($f.Extension -ne '.xml') { continue }
			foreach ($m in [regex]::Matches([System.IO.File]::ReadAllText($f.FullName), '\buuid="([^"]+)"')) {
				$u = $m.Groups[1].Value.ToLowerInvariant()
				if (-not $idx.ContainsKey($u)) { $idx[$u] = $f.FullName }
			}
		}
	}
	$script:srcChildUuidIndex[$dir] = $idx
	return $idx
}

# Один заимствованный объект (с подобъектами и формами — по области): возвращает итоговое имя
# Канон каркаса подсистемы: <Content/> и PropertyState CommandInterface (2.19+). Apply пишет,
# Check только сообщает (считаемая заметка — проверка предсказывает последующую правку).
function Update-SubsystemShellCanon([string]$file, $row, [bool]$apply) {
	if (-not (Test-Path -LiteralPath $file)) { return }
	$t = [System.IO.File]::ReadAllText($file)
	$missing = @()
	if ($t -notmatch '<Content\b') { $missing += '<Content/>' }
	if (((Get-FormatRank $script:formatVersion) -ge 219) -and ($t -notmatch '<xr:Property>CommandInterface</xr:Property>')) { $missing += 'PropertyState' }
	if ($missing.Count -eq 0) { return }
	if (-not $apply) {
		Add-ActNote $row ("old shell: missing " + ($missing -join ', ') + " (repair with -Actualize)") $false
		return
	}
	$style = Detect-XmlStyle $file
	$nl = if ($t.Contains("`r`n")) { "`r`n" } else { "`n" }
	$done = @()
	if ($missing -contains '<Content/>') {
		$n = [regex]::new('(<ExtendedConfigurationObject>[^<]*</ExtendedConfigurationObject>)').Replace($t, ('$1' + $nl + "`t`t`t<Content/>"), 1)
		if ($n -eq $t) {
			$mP = [regex]::Match($t, '(?m)^([ \t]*)</Properties>')
			if ($mP.Success) { $n = $t.Insert($mP.Index, ($mP.Groups[1].Value + "`t<Content/>" + $nl)) }
		}
		if ($n -cne $t) { [System.IO.File]::WriteAllText($file, $n, (Get-StyleEncoding $style)); $t = $n; $done += '<Content/>' }
	}
	if ($missing -contains 'PropertyState') {
		$empty = [regex]::Match($t, '([ \t]*)<InternalInfo\s*/>')
		$open = [regex]::Match($t, '(?s)([ \t]*)<InternalInfo>(.*?)</InternalInfo>')
		$stateDone = $false
		if ($empty.Success -and (-not $open.Success -or $empty.Index -lt $open.Index)) {
			$bi = $empty.Groups[1].Value
			$block = Build-PropertyStateXml 'CommandInterface' ($bi + "`t") $nl
			$rep = "${bi}<InternalInfo>${nl}${block}${nl}${bi}</InternalInfo>"
			$t = $t.Remove($empty.Index, $empty.Length).Insert($empty.Index, $rep)
			$stateDone = $true
		} elseif ($open.Success) {
			$bi = $open.Groups[1].Value
			$block = Build-PropertyStateXml 'CommandInterface' ($bi + "`t") $nl
			$closeAt = $open.Index + $open.Length - "</InternalInfo>".Length - $bi.Length
			$t = $t.Insert($closeAt, "${block}${nl}")
			$stateDone = $true
		} else {
			# InternalInfo нет вовсе — создать перед Properties (канон 2.19+)
			$mP = [regex]::Match($t, '(?m)^([ \t]*)<Properties>')
			if ($mP.Success) {
				$pi = $mP.Groups[1].Value
				$block = Build-PropertyStateXml 'CommandInterface' ($pi + "`t") $nl
				$ins = "${pi}<InternalInfo>${nl}${block}${nl}${pi}</InternalInfo>${nl}"
				$t = $t.Insert($mP.Index, $ins)
				$stateDone = $true
			}
		}
		if ($stateDone) { [System.IO.File]::WriteAllText($file, $t, (Get-StyleEncoding $style)); $done += 'PropertyState' }
	}
	if ($done.Count -gt 0) { Add-ActNote $row ("old shell: added " + ($done -join ', ')) $true }
}

function Actualize-BorrowedObject([string]$typeName, [string]$objName, $scope) {
	$dirName = $childTypeDirMap[$typeName]
	$objFile = Join-Path (Join-Path $extDir $dirName) "$objName.xml"
	$text = [System.IO.File]::ReadAllText($objFile)
	$root = Get-MdRoot $text
	if (-not $root -or -not (Test-ElementAdopted $text $root)) {
		Info "${typeName}.${objName}: own object of the extension — nothing to actualize"
		return $objName
	}
	$ctx = @{ Text = $text; Edits = (New-Object System.Collections.Generic.List[object]); Eol = (Get-TextEol $text); Shells = (New-Object System.Collections.Generic.List[object]); FormRenames = @{} }
	# На временном имени (обмен именами) объект показывается под прежним
	$shown = $objName
	foreach ($sw in $script:swapPending) { if ($sw.TypeName -eq $typeName -and $sw.Tmp -ceq $objName) { $shown = $sw.Shown } }
	$row = New-ActRow "$typeName.$shown"
	$objLink = Get-ElementLink $text $root
	# Два заимствованных объекта связаны с одним объектом источника: платформа не грузит расширение
	# («Не найден объект …», замер М15). Какой лишний — решает человек: у обоих могут быть данные
	if ($objLink) {
		# Индекс — по состоянию до правок; за запуск имена меняются (обмен через временное имя), поэтому
		# двойник подтверждается текущей связью в его файле
		$twins = @((Get-ExtLinkIndex $typeName)[$objLink.ToLowerInvariant()] | Where-Object {
			# Имена в 1С без учёта регистра: «goods» в ChildObjects и «Goods» в файле — один объект
			if ($_ -ieq $objName -or -not (Test-ObjectAdopted $typeName $_)) { return $false }
			$tt = [System.IO.File]::ReadAllText((Join-Path (Join-Path $extDir $dirName) "$_.xml"))
			$tl = Get-ElementLink $tt (Get-MdRoot $tt)
			return [bool]($tl -and $tl.ToLowerInvariant() -eq $objLink.ToLowerInvariant())
		})
		if ($twins.Count -gt 0) {
			$row.Status = 'DUPLICATE LINK'
			Add-ActNote $row "bound to the same source object as $(($twins | ForEach-Object { "$typeName.$_" }) -join ', ') — the platform does not load the extension; remove the extra one by hand (both may hold data)" $false
			$script:actBlocked["$typeName.$objName"] = $true
			return $objName
		}
	}
	$id = Resolve-FileIdentity (Join-Path $cfgDir $dirName) $objName $objLink
	if (-not $objLink) { $id = Resolve-IdentityByChildren $id (Join-Path $cfgDir $dirName) $text $root $row }
	Set-IdentityStatus $row $id $objName
	if ($id.Kind -eq 'Replaced' -or $id.Kind -eq 'Missing') { $script:actBlocked["$typeName.$objName"] = $true; return $objName }
	$srcText = [System.IO.File]::ReadAllText($id.Src.File)
	$srcRoot = Get-MdRoot $srcText
	$srcName = $id.Src.Name
	if (-not $objLink -and $id.Src) { Add-MissingLink $ctx $row $root $id.Src.Uuid }
	if ($scope.Kind -eq 'Object') {
		Sync-AdoptedProperties $ctx $row $root $srcText $srcRoot
	}
	$renames = New-Object System.Collections.Generic.List[object]
	if ($scope.Kind -eq 'Object') {
		Sync-AdoptedChildren $ctx $root $srcText $srcRoot "$typeName.$shown" '' $null $null $renames "$typeName.$objName"
	} elseif ($scope.Kind -eq 'Sub') {
		Sync-AdoptedChildren $ctx $root $srcText $srcRoot "$typeName.$shown" '' @{ Kind = $scope.SubKind; Name = $scope.SubName } $scope.ColName $renames "$typeName.$objName"
	}
	if ($typeName -eq 'CommonForm' -and $scope.Kind -eq 'Object') {
		Compare-BorrowedForm $row (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Ext/Form.xml") $typeName $srcName $srcName (Join-Path (Join-Path (Join-Path $cfgDir $dirName) $srcName) "Ext/Form.xml")
	} elseif ($scope.Kind -ne 'Sub') {
		foreach ($fm in [regex]::Matches($text, '<Form>([^<]+)</Form>')) {
			$fn = $fm.Groups[1].Value
			if ($scope.Kind -eq 'Form' -and $fn -cne $scope.FormName) { continue }
			Actualize-BorrowedForm $ctx $typeName $objName $fn $srcName
		}
	}
	# Строка самого объекта при повторе по подобъекту или форме — только если с объектом что-то произошло
	$row.Optional = ($scope.Kind -ne 'Object')
	if ($ctx.Edits.Count -gt 0) {
		$style = Detect-XmlStyle $objFile
		[System.IO.File]::WriteAllText($objFile, (Apply-TextEdits $text $ctx.Edits), (Get-StyleEncoding $style))
	}
	# Переименованные формы — ссылки на них (основная форма объекта, команды, подсистемы…), одним проходом
	if ($ctx.FormRenames.Count -gt 0) { Rename-SubObjectRefs "$typeName.$objName.Form" $ctx.FormRenames | Out-Null }
	foreach ($sh in $ctx.Shells) {
		$refs = if ($sh.Ref) { @($sh.Ref) } else { @(Collect-ReferenceTypes @($sh.Xml)) }
		foreach ($rt in $refs) {
			if (Test-ObjectAdopted $rt.TypeName $rt.ObjName) { continue }
			Borrow-ObjectShell $rt.TypeName $rt.ObjName
			if (Test-ObjectAdopted $rt.TypeName $rt.ObjName) { Add-ActNote $sh.Row "borrowed as a shell: $($rt.TypeName).$($rt.ObjName)" $true }
		}
	}
	# Переименованные подобъекты — пути к данным в формах этого объекта
	# Группы по уровню (путь формы, путь ссылки) — в порядке появления: ТЧ переименовывается раньше
	# своих колонок, их пути уже идут по новому имени ТЧ
	$formsDir = Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms"
	$pathGroups = [ordered]@{}; $refGroups = [ordered]@{}
	foreach ($rn in $renames) {
		if (-not $pathGroups.Contains($rn.Prefix)) { $pathGroups[$rn.Prefix] = New-Object System.Collections.Hashtable ([System.StringComparer]::Ordinal) }
		if (-not $refGroups.Contains($rn.RefPath)) { $refGroups[$rn.RefPath] = New-Object System.Collections.Hashtable ([System.StringComparer]::Ordinal) }
		$pathGroups[$rn.Prefix][$rn.Old] = $rn.New
		$refGroups[$rn.RefPath][$rn.Old] = $rn.New
	}
	$pathCounts = @{}; $refCounts = @{}
	foreach ($pfx in $pathGroups.Keys) {
		if (-not (Test-Path -LiteralPath $formsDir)) { break }
		foreach ($fx in (Get-ChildItem -LiteralPath $formsDir -Recurse -File -Filter 'Form.xml')) {
			$c = Rename-FormDataPaths $fx.FullName $pfx $pathGroups[$pfx]
			foreach ($k in $c.Keys) { $pathCounts["$pfx|$k"] = $c[$k] + [int]$pathCounts["$pfx|$k"] }
		}
	}
	foreach ($rp in $refGroups.Keys) {
		$c = Rename-SubObjectRefs $rp $refGroups[$rp]
		foreach ($k in $c.Keys) { $refCounts["$rp|$k"] = $c[$k] }
	}
	foreach ($rn in $renames) {
		$cnt = [int]$pathCounts["$($rn.Prefix)|$($rn.Old)"]
		if ($cnt -gt 0) { Add-ActNote $rn.Row "form data paths updated: $cnt" $true }
		$refCnt = [int]$refCounts["$($rn.RefPath)|$($rn.Old)"]
		if ($refCnt -gt 0) { Add-ActNote $rn.Row "references in the extension XML updated: $refCnt" $true }
		Add-MentionsNote $rn.Row $rn.Old $rn.New $rn.TakenBy
	}
	if ($id.Kind -eq 'Renamed') {
		$row.Status = 'RENAMED'
		if (Test-EditAllowed) {
			if (Rename-BorrowedObject $typeName $objName $srcName $row) {
				Add-ActNote $row "renamed: $shown -> $srcName (files, ChildObjects, type references in the extension XML)" $true
				$oldSrc = Join-Path (Join-Path $cfgDir $dirName) "$shown.xml"
				$taken = if ((Test-Path -LiteralPath $oldSrc) -and (Read-SourceHead $oldSrc).Name -ceq $shown) { "$typeName.$shown" } else { '' }
				Add-MentionsNote $row $shown $srcName $taken
				if ($typeName -eq 'Subsystem') { Update-SubsystemShellCanon (Join-Path (Join-Path $extDir $dirName) "$srcName.xml") $row $true }
				return $srcName
			}
		} else {
			Add-ActNote $row "renamed in the source: $objName -> $srcName" $false
		}
	}
	if ($typeName -eq 'Subsystem') { Update-SubsystemShellCanon $objFile $row (Test-EditAllowed) }
	return $objName
}

# Актуализация вложенной подсистемы (Check и Apply): идентичность по ECO среди братьев источника,
# переименование, регистрация в родителе, канон каркаса. Плоские свойства каркаса не синхронизируются:
# объявлены только Content (аддитивный) и PropertyState.
function Actualize-NestedSubsystem($pi) {
	$loc = Get-SubsystemLocation $pi.Hierarchy
	# На временном имени (обмен именами) объект показывается под прежним
	$shownDisplay = $loc.Display
	foreach ($sw in $script:swapPending) {
		if ($sw.Hierarchy -and $sw.Tmp -ceq $loc.ObjName -and ((@($sw.Hierarchy) -join '.') -ieq (@($loc.Chain) -join '.'))) { $shownDisplay = $sw.ShownDisplay; break }
	}
	$row = New-ActRow $shownDisplay
	if (-not (Test-Path -LiteralPath $loc.ExtFile)) { $row.Status = 'NOT BORROWED'; return $null }
	$text = [System.IO.File]::ReadAllText($loc.ExtFile)
	$root = Get-MdRoot $text
	if (-not $root -or -not (Test-ElementAdopted $text $root)) {
		Add-ActNote $row "$($loc.Display) is present but not borrowed (not Adopted)" $false
		return $null
	}
	$objLink = Get-ElementLink $text $root
	if ($objLink) {
		$dups = @(Find-DuplicateSubsystemLinks $objLink $loc.ExtFile)
		if ($dups.Count -gt 0) {
			$row.Status = 'DUPLICATE LINK'
			$names = [string]::Join(', ', $dups)
			Add-ActNote $row "bound to the same source object as $names — the platform does not load the extension; remove the extra one by hand (both may hold data)" $false
			$script:actBlocked[$loc.Display] = $true
			return $null
		}
	}
	$id = Resolve-FileIdentity $loc.SrcDir $loc.ObjName $objLink
	if (-not $objLink) { $id = Resolve-IdentityByChildren $id $loc.SrcDir $text $root $row }
	if (-not $objLink -and $id.Src) {
		# Связь потеряна, объект опознан — восстановить ECO (в Check — только заметка)
		$ctxL = @{ Text = $text; Edits = (New-Object System.Collections.Generic.List[object]); Eol = (Get-TextEol $text) }
		Add-MissingLink $ctxL $row $root $id.Src.Uuid
		if ($ctxL.Edits.Count -gt 0) {
			$text = Apply-TextEdits $text $ctxL.Edits
			[System.IO.File]::WriteAllText($loc.ExtFile, $text, (Get-StyleEncoding (Detect-XmlStyle $loc.ExtFile)))
			$objLink = $id.Src.Uuid
			$root = Get-MdRoot $text
		}
	}
	Set-IdentityStatus $row $id $loc.ObjName
	if ($id.Kind -eq 'Replaced' -or $id.Kind -eq 'Missing') { $script:actBlocked[$loc.Display] = $true; return $null }
	$curLoc = $loc; $curName = $loc.ObjName
	if ($id.Kind -eq 'Renamed') {
		$row.Status = 'RENAMED'
		$curName = $id.Src.Name
		if (Test-EditAllowed) {
			$newLoc = Rename-NestedSubsystem $loc $curName $row $shownDisplay
			if (-not $newLoc) { $script:actBlocked[$loc.Display] = $true; return $null }
			$curLoc = $newLoc
		} else {
			$newDisplay = 'Subsystem.' + ((@($loc.ParentHierarchy) + $curName) -join '.Subsystem.')
			Add-ActNote $row "renamed in the source: $shownDisplay -> $newDisplay" $false
		}
	}
	# Регистрация всей цепочки: корень — в Configuration.xml, каждый уровень — в родителе.
	# В Check при переименованном источнике проверяем фактическое (старое) имя на диске.
	$regLoc = $curLoc
	if ($id.Kind -eq 'Renamed' -and -not (Test-EditAllowed)) { $regLoc = $loc }
	for ($ri = 0; $ri -lt $regLoc.Chain.Count; $ri++) {
		if ($ri -eq 0) {
			if (-not (Test-RootChildRegistered 'Subsystem' $regLoc.Chain[0])) {
				if (Test-EditAllowed) {
					Add-ToChildObjects 'Subsystem' $regLoc.Chain[0]
					Add-ActNote $row "registered in Configuration.xml ChildObjects" $true
				} else {
					Add-ActNote $row "not registered in Configuration.xml ChildObjects" $false
				}
			}
		} else {
			$parentFile = Get-SubsystemRelPath $extDir @($regLoc.Chain[0..($ri - 1)])
			if (-not (Test-Path -LiteralPath $parentFile)) {
				Add-ActNote $row "parent subsystem file not found: $parentFile" $false
				continue
			}
			if (-not (Test-ChildInSubsystem $parentFile $regLoc.Chain[$ri])) {
				if (Test-EditAllowed) {
					Register-ChildInSubsystem $parentFile $regLoc.Chain[$ri]
					Add-ActNote $row "registered in the parent ChildObjects" $true
				} else {
					Add-ActNote $row "not registered in the parent ChildObjects" $false
				}
			}
		}
	}
	Update-SubsystemShellCanon $curLoc.ExtFile $row (Test-EditAllowed)
	return $curName
}

# Отчёт актуализации: строка на элемент, отложенные правки — с пометкой
$script:actUnresolved = @()
$script:objRenamed = @{}
$script:subRenamed = @{}
$script:nestedRenamed = @{}
# Объекты, оставленные без изменений до решения человека (подмена, нет в источнике, дубль связи)
$script:actBlocked = @{}
$script:formRenamed = @{}
function Write-ActReport {
	Resolve-PendingMentions
	if ($script:actRows.Count -eq 0) { return 0 }
	Write-Host ""
	Write-Host $(if ($script:actMode -eq 'Check') { "=== Actualization check ===" } else { "=== Actualization ===" })
	$notUpToDate = 0
	foreach ($r in $script:actRows) {
		if ($r.Optional -and $r.Notes.Count -eq 0 -and -not $r.Status) { continue }
		$changes = @($r.Notes | Where-Object { $_.Applied })
		$counted = @($r.Notes | Where-Object { -not $_.Info })
		$st = $r.Status
		if (-not $st) {
			if ($counted.Count -eq 0) { $st = 'UP-TO-DATE' }
			elseif ($script:actMode -eq 'Check') { $st = 'OUTDATED' }
			elseif ($changes.Count -gt 0) { $st = 'ACTUALIZED' }
			else { $st = 'OUTDATED' }
		}
		if ($st -ne 'UP-TO-DATE') { $notUpToDate++ }
		if ($st -eq 'REPLACED' -or $st -eq 'NOT FOUND' -or $st -eq 'NAME CONFLICT' -or $st -eq 'DUPLICATE LINK') { $script:actUnresolved += "$($r.Path) ($($st.ToLower()))" }
		Write-Host "[$st] $($r.Path)"
		foreach ($n in $r.Notes) { Write-Host "    - $($n.Text)" }
	}
	return $notUpToDate
}

# Вложенные adopted-подсистемы под цепочкой (preorder: предок раньше потомков)
function Get-NestedAdoptedItems([string[]]$chain) {
	$res = @()
	$file = Get-SubsystemRelPath $extDir $chain
	$dir = Join-Path (Join-Path (Split-Path $file -Parent) $chain[-1]) 'Subsystems'
	if (-not (Test-Path -LiteralPath $dir)) { return $res }
	foreach ($f in (Get-ChildItem -LiteralPath $dir -Filter '*.xml' -File | Sort-Object Name)) {
		$t = [System.IO.File]::ReadAllText($f.FullName)
		if ($t -notmatch '<ObjectBelonging>Adopted</ObjectBelonging>') { continue }
		$childChain = @($chain) + $f.BaseName
		$res += 'Subsystem.' + ($childChain -join '.Subsystem.')
		$res += Get-NestedAdoptedItems $childChain
	}
	return $res
}

# Все заимствованные объекты расширения (область -Check / -Actualize без -Object)
function Get-AllAdoptedItems {
	$res = @()
	foreach ($child in $script:childObjsEl.ChildNodes) {
		if ($child.NodeType -ne 'Element') { continue }
		$t = $child.LocalName; $n = $child.InnerText.Trim()
		if (-not $childTypeDirMap.ContainsKey($t) -or $t -eq 'Language') { continue }
		$f = Join-Path (Join-Path $extDir $childTypeDirMap[$t]) "$n.xml"
		if (-not (Test-Path -LiteralPath $f)) { continue }
		$head = [System.IO.File]::ReadAllText($f)
		if ($head -match '<ObjectBelonging>Adopted</ObjectBelonging>') { $res += "$t.$n" }
		if ($t -eq 'Subsystem') { $res += Get-NestedAdoptedItems @($n) }
	}
	return $res
}

# Подобъект из -Object уже заимствован? (тогда его актуализируем, а не заимствуем)
function Test-SubBorrowed($pi) {
	if (-not (Test-ObjectAdopted $pi.TypeName $pi.ObjName)) { return $false }
	$objFile = Join-Path (Join-Path $extDir $pi.DirName) "$($pi.ObjName).xml"
	$text = [System.IO.File]::ReadAllText($objFile)
	$root = Get-MdRoot $text
	$c = Get-ExtChildElement $text $root $pi.SubKind $pi.SubName
	if (-not $c) { return $false }
	if (-not (Test-ElementAdopted $text $c)) { return $false }
	if (-not $pi.ColName) { return $true }
	$cc = Get-ExtChildElement $text $c 'Attribute' $pi.ColName
	return [bool]($cc -and (Test-ElementAdopted $text $cc))
}

# В заимствованной форме нет правок расширения: основная часть совпадает с BaseForm (так её и создаёт
# заимствование). Тогда пересобрать её — например, с основным реквизитом — нечего терять.
function Test-FormUnedited([string]$formXml) {
	if (-not (Test-Path -LiteralPath $formXml)) { return $false }
	$text = [System.IO.File]::ReadAllText($formXml)
	$form = Get-XmlElementAt $text ([regex]::Match($text, '<Form[\s>]').Index)
	if (-not $form) { return $false }
	$base = Get-XmlChild $text $form 'BaseForm'
	if (-not $base) { return $false }
	$main = New-Object System.Text.StringBuilder
	foreach ($c in (Get-XmlChildren $text $form)) { if ($c.Local -cne 'BaseForm') { $main.Append((Get-NormXml (Get-XmlOuter $text $c))) | Out-Null } }
	$orig = New-Object System.Text.StringBuilder
	foreach ($c in (Get-XmlChildren $text $base)) { $orig.Append((Get-NormXml (Get-XmlOuter $text $c))) | Out-Null }
	return ($main.ToString() -ceq $orig.ToString())
}

function Test-FormBorrowed($pi) {
	if ($pi.IsCommonForm) { return (Test-ObjectAdopted $pi.TypeName $pi.ObjName) }
	$f = Join-Path (Join-Path (Join-Path (Join-Path $extDir $pi.DirName) $pi.ObjName) "Forms") "$($pi.FormName).xml"
	return [bool]((Test-Path -LiteralPath $f) -and (Test-XmlFileAdopted $f))
}

# Явный запрос элемента, путь которого занят собственным (не Adopted) объектом/подобъектом/формой.
function Get-OwnConflictLabel($pi) {
	if ($pi.Error) { return $null }
	if ($pi.IsNestedSubsystem) {
		$prefix = @()
		foreach ($h in @($pi.Hierarchy)) {
			$prefix += $h
			$extFile = Get-SubsystemRelPath $extDir $prefix
			if (Test-Path -LiteralPath $extFile) {
				$t = [System.IO.File]::ReadAllText($extFile)
				$r = Get-MdRoot $t
				if (-not $r -or -not (Test-ElementAdopted $t $r)) {
					return ('Subsystem.' + ($prefix -join '.Subsystem.'))
				}
			}
		}
		return $null
	}
	$typeName = $pi.TypeName; $objName = $pi.ObjName
	if ($pi.IsCommonForm) {
		$formFile = Join-Path (Join-Path $extDir $pi.DirName) "${objName}.xml"
		if ((Test-Path -LiteralPath $formFile) -and -not (Test-XmlFileAdopted $formFile)) { return "$typeName.$objName" }
		return $null
	}
	if ($pi.SubKind) {
		if (-not (Test-ObjectExists $typeName $objName)) { return $null }
		if (-not (Test-ObjectAdopted $typeName $objName)) { return "$typeName.$objName (parent object)" }
		$objFile = Join-Path (Join-Path $extDir $pi.DirName) "${objName}.xml"
		$text = [System.IO.File]::ReadAllText($objFile)
		$root = Get-MdRoot $text
		$sub = Get-ExtChildElement $text $root $pi.SubKind $pi.SubName
		if ($sub) {
			if (-not (Test-ElementAdopted $text $sub)) { return "$typeName.$objName.$($pi.SubKind).$($pi.SubName)" }
			if ($pi.ColName) {
				$col = Get-ExtChildElement $text $sub 'Attribute' $pi.ColName
				if ($col -and -not (Test-ElementAdopted $text $col)) { return "$typeName.$objName.$($pi.SubKind).$($pi.SubName).Attribute.$($pi.ColName)" }
			}
		}
		return $null
	}
	if ($pi.FormName) {
		if ((Test-ObjectExists $typeName $objName) -and -not (Test-ObjectAdopted $typeName $objName)) { return "$typeName.$objName (parent object)" }
		$formFile = Join-Path (Join-Path (Join-Path (Join-Path $extDir $pi.DirName) $objName) "Forms") "$($pi.FormName).xml"
		if ((Test-Path -LiteralPath $formFile) -and -not (Test-XmlFileAdopted $formFile)) { return "$typeName.$objName.Form.$($pi.FormName)" }
		return $null
	}
	if ((Test-ObjectExists $typeName $objName) -and -not (Test-ObjectAdopted $typeName $objName)) { return "$typeName.$objName" }
	return $null
}

# С -BorrowMainAttribute реквизиты берутся у объекта из типа основного реквизита формы. Если это не
# владелец формы и его нет в конфигурации-источнике, форма в расширении не загрузится — отказываем
# до записи, расширение не трогаем.
if ($BorrowMainAttribute) {
	foreach ($item in $items) {
		$pi = Split-BorrowItem $item
		# Неверный элемент и нет самой формы — об этом скажет основной цикл
		if ($pi.Error -or -not $pi.SrcFormXml -or -not (Test-Path $pi.SrcFormXml)) { continue }
		$pDoc = New-Object System.Xml.XmlDocument
		$pDoc.Load($pi.SrcFormXml)
		if ($pi.IsCommonForm) {
			$pOwner = Resolve-CommonFormOwner $pDoc.DocumentElement
			if (-not $pOwner -or $pOwner.Kind -ne 'Object') { continue }
		} else {
			$pOwner = Resolve-MainAttributeObject $pDoc.DocumentElement $pi.TypeName $pi.ObjName
			if ($pOwner.TypeName -eq $pi.TypeName -and $pOwner.ObjName -eq $pi.ObjName) { continue }
		}
		$pFound = $childTypeDirMap.ContainsKey($pOwner.TypeName) -and
			(Test-Path (Join-Path (Join-Path $cfgDir $childTypeDirMap[$pOwner.TypeName]) "$($pOwner.ObjName).xml"))
		if (-not $pFound) {
			Write-Error "Основной реквизит формы ${item} ссылается на $($pOwner.TypeName).$($pOwner.ObjName), а его нет в конфигурации-источнике — форма в расширении не загрузится. Расширение не изменено"
			exit 1
		}
	}
}

# Элементы разобраны и подобъекты найдены в источнике ДО записи: ошибка в любом элементе пакета —
# расширение не тронуто
$script:subObjectSources = @{}
# Элементы, названные именем источника, но заимствованные под прежним, — к имени расширения
$items = @($items | ForEach-Object { Resolve-ItemByLink $_ })
# Явный запрос на путь, занятый собственным (не Adopted) объектом/подобъектом/формой — отказ до записи.
# В режиме -Check это отчёт: собственный объект попадёт в [NOT BORROWED].
if (-not $Check) {
	foreach ($item in $items) {
		$conflict = Get-OwnConflictLabel (Split-BorrowItem $item)
		if ($conflict) { Fail-OwnObjectConflict $conflict }
	}
}
foreach ($item in $items) {
	$pi = Split-BorrowItem $item
	if ($pi.Error) {
		Write-Error $pi.Error
		exit 1
	}
	# Вложенная подсистема: источник проверяется до записи только для нового каркаса; уже
	# заимствованную -Check/повтор разбирают отчётом (как плоские объекты), не отказом
	if ($pi.IsNestedSubsystem) {
		$leafFile = Get-SubsystemRelPath $extDir @($pi.Hierarchy)
		if (-not (Test-Path -LiteralPath $leafFile)) {
			$srcFile = Get-SubsystemRelPath $cfgDir @($pi.Hierarchy)
			if (-not (Test-Path -LiteralPath $srcFile)) {
				Write-Error "Source object not found: $srcFile. Extension not changed"
				exit 1
			}
		}
		continue
	}
	if (-not $pi.SubKind) { continue }
	# Уже заимствованный подобъект актуализируется — его может не быть в источнике под этим именем
	if (Test-SubBorrowed $pi) { continue }
	$subSrc = Resolve-SubObjectSource $pi
	if ($subSrc.Error) {
		Write-Error "$($subSrc.Error). Extension not changed"
		exit 1
	}
	$script:subObjectSources[$item] = $subSrc
}

# Повтор по заимствованному и -Actualize — актуализация (с -Actualize без -Object — всё расширение); -Check — отчёт
$script:actMode = if ($Check) { 'Check' } else { 'Apply' }
if ($items.Count -eq 0) { $items = @(Get-AllAdoptedItems) }

if ($Check) {
	foreach ($item in $items) {
		$pi = Split-BorrowItem $item
		if ($pi.IsNestedSubsystem) {
			if (Test-Path -LiteralPath (Get-SubsystemRelPath $extDir @($pi.Hierarchy))) {
				Actualize-NestedSubsystem $pi | Out-Null
			} else {
				$nb = New-ActRow $item
				$nb.Status = 'NOT BORROWED'
			}
			continue
		}
		if ($pi.SubKind) { $borrowed = Test-SubBorrowed $pi }
		elseif ($pi.FormName) { $borrowed = Test-FormBorrowed $pi }
		else { $borrowed = Test-ObjectAdopted $pi.TypeName $pi.ObjName }
		if (-not $borrowed) {
			$nb = New-ActRow $item
			$nb.Status = 'NOT BORROWED'
			continue
		}
		if ($pi.SubKind) { Actualize-BorrowedObject $pi.TypeName $pi.ObjName @{ Kind = 'Sub'; SubKind = $pi.SubKind; SubName = $pi.SubName; ColName = $pi.ColName } | Out-Null }
		elseif ($pi.FormName -and -not $pi.IsCommonForm) { Actualize-BorrowedObject $pi.TypeName $pi.ObjName @{ Kind = 'Form'; FormName = $pi.FormName } | Out-Null }
		else { Actualize-BorrowedObject $pi.TypeName $pi.ObjName @{ Kind = 'Object' } | Out-Null }
	}
	$bad = Write-ActReport
	exit $(if ($bad -gt 0) { 1 } else { 0 })
}

# -Actualize: явный батч обрабатываем предками вперёд — потомок в старом каталоге ищется по
# источнику, который переименуется только при обработке предка. Обычный borrow сохраняет
# порядок пользователя (он же порядок регистрации в ChildObjects).
if ($Actualize) {
	$ordered = New-Object System.Collections.Generic.List[object]
	$orderIdx = 0
	foreach ($it in $items) {
		$pi = Split-BorrowItem $it
		$depth = if ($pi.IsNestedSubsystem) { @($pi.Hierarchy).Count } else { 0 }
		$ordered.Add([pscustomobject]@{ Item = $it; Depth = $depth; Index = $orderIdx })
		$orderIdx++
	}
	$items = @($ordered | Sort-Object -Property Depth, Index | ForEach-Object { $_.Item })
}

foreach ($item in $items) {
	# Предок мог переименоваться раньше в этом запуске — элементы -Actualize собраны до правок
	$item = Convert-NestedItemName $item
	$pi = Split-BorrowItem $item
	if ($pi.Error) {
		Write-Error $pi.Error
		exit 1
	}
	# Вложенная подсистема: своя ветка до общего разбора — пути, каркасы и регистрация у неё иные
	if ($pi.IsNestedSubsystem) {
		$leafFile = Get-SubsystemRelPath $extDir @($pi.Hierarchy)
		if (-not (Test-Path -LiteralPath $leafFile)) {
			Info "Borrowing ${item}..."
			Borrow-SubsystemChain $pi
		} else {
			Info "Actualizing ${item}..."
			Actualize-NestedSubsystem $pi | Out-Null
		}
		continue
	}
	# Объект переименован раньше в этом запуске (вслед за источником) — элемент пакета идёт под новым именем
	$origObjName = $pi.ObjName
	$renamedTo = $script:objRenamed["$($pi.TypeName).$($pi.ObjName)"]
	if ($renamedTo) {
		$item = $item -replace ('^([^.]+)\.' + [regex]::Escape($pi.ObjName) + '(?=\.|$)'), ('$1.' + $renamedTo.Replace('$', '$$'))
		$pi = Split-BorrowItem $item
	}
	# То же для подобъекта (и колонки ТЧ), переименованного раньше в этом запуске. Ключ — под тем именем
	# объекта, какое было при переименовании подобъекта: прежним, если объект переименован следом
	if ($pi.SubKind) {
		$subKey = "$($pi.TypeName).$($pi.ObjName).$($pi.SubKind).$($pi.SubName)"
		$oldKey = "$($pi.TypeName).$origObjName.$($pi.SubKind).$($pi.SubName)"
		$subNew = if ($script:subRenamed[$subKey]) { $script:subRenamed[$subKey] } else { $script:subRenamed[$oldKey] }
		$colNew = $null
		if ($pi.ColName) { $colNew = if ($script:subRenamed["$subKey.Attribute.$($pi.ColName)"]) { $script:subRenamed["$subKey.Attribute.$($pi.ColName)"] } else { $script:subRenamed["$oldKey.Attribute.$($pi.ColName)"] } }
		if ($subNew -or $colNew) {
			$item = "$($pi.TypeName).$($pi.ObjName).$($pi.SubKind).$(if ($subNew) { $subNew } else { $pi.SubName })"
			if ($pi.ColName) { $item += ".Attribute.$(if ($colNew) { $colNew } else { $pi.ColName })" }
			$pi = Split-BorrowItem $item
		}
	}
	# И для формы, переименованной раньше в этом запуске (ключ — под именем объекта на момент переименования)
	if ($pi.FormName -and -not $pi.IsCommonForm) {
		$fNew = $script:formRenamed["$($pi.TypeName).$($pi.ObjName).$($pi.FormName)"]
		if (-not $fNew) { $fNew = $script:formRenamed["$($pi.TypeName).$origObjName.$($pi.FormName)"] }
		if ($fNew) {
			$item = "$($pi.TypeName).$($pi.ObjName).Form.$fNew"
			$pi = Split-BorrowItem $item
		}
	}
	$typeName = $pi.TypeName; $objName = $pi.ObjName; $formName = $pi.FormName; $isCommonForm = $pi.IsCommonForm
	$dirName = $childTypeDirMap[$typeName]

	if ($pi.SubKind) {
		if (Test-SubBorrowed $pi) {
			Info "Actualizing ${item}..."
			$objName = Actualize-BorrowedObject $typeName $objName @{ Kind = 'Sub'; SubKind = $pi.SubKind; SubName = $pi.SubName; ColName = $pi.ColName }
			# ТЧ целиком просят под собственные реквизиты — то же предупреждение, что при первом заимствовании
			if ($pi.SubKind -ceq 'TabularSection' -and -not $pi.ColName) {
				if ($script:tsOwnColumnsBlocked -ccontains $typeName) {
					Warn "  ${typeName}: own attributes cannot be added to a borrowed tabular section of this kind — the platform rejects them on database update"
				} elseif ($script:tsOwnColumnsFromPlatform.ContainsKey($typeName)) {
					Warn "  ${typeName}: own attributes in a borrowed tabular section are accepted only from platform $($script:tsOwnColumnsFromPlatform[$typeName])"
				}
			}
		} else {
			Info "Borrowing ${item}..."
			Borrow-SubObject $pi $script:subObjectSources[$item]
			$borrowedCount++
		}
	} elseif ($formName) {
		# --- Form borrowing ---
		$formExists = Test-FormBorrowed $pi
		$verb = if ($formExists) { "Actualizing" } else { "Borrowing" }
		if ($isCommonForm) { Info "$verb common form ${typeName}.${objName}..." }
		else { Info "$verb form ${typeName}.${objName}.Form.${formName}..." }

		# Auto-borrow parent object if not yet borrowed
		if (-not $isCommonForm) { Ensure-ParentBorrowed $typeName $objName }

		$hasBMA = [bool]$BorrowMainAttribute
		$rebuildForm = $false
		if ($formExists) {
			# Уже заимствованную форму не переписываем: в Form.xml правки расширения
			if ($isCommonForm) { $newName = Actualize-BorrowedObject $typeName $objName @{ Kind = 'Object' } }
			else { $newName = Actualize-BorrowedObject $typeName $objName @{ Kind = 'Form'; FormName = $formName } }
			# Форма (и объект) могли переименоваться вслед за источником — дальше идём под новыми именами
			$newForm = if ($isCommonForm) { $null } else { $script:formRenamed["$typeName.$objName.$formName"] }
			if ($newName -cne $objName -or $newForm) {
				if ($newForm) { $formName = $newForm }
				$item = if ($isCommonForm) { "$typeName.$newName" } else { "$typeName.$newName.Form.$formName" }
				$pi = Split-BorrowItem $item
				$objName = $newName
			}
			if ($hasBMA) {
				$exFormXml = if ($isCommonForm) { Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Ext/Form.xml" }
					else { Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $extDir $dirName) $objName) "Forms") $formName) "Ext/Form.xml" }
				if ((Test-Path -LiteralPath $exFormXml) -and -not ([System.IO.File]::ReadAllText($exFormXml) -match '<MainAttribute>true</MainAttribute>')) {
					# Форма без основного реквизита: правок расширения нет — пересобираем с ним, есть — не трогаем
					if (Test-FormUnedited $exFormXml) {
						Info "  The form has no edits of the extension — rebuilt with its main attribute"
						$rebuildForm = $true
					} else {
						Warn "  The form is already borrowed without its main attribute and has edits of the extension; Form.xml is kept, so the attributes below are borrowed into the object but the form does not show them"
					}
				}
			}
		}
		if (-not $formExists -or $rebuildForm) {
			$formFiles = Borrow-Form $typeName $objName $formName -BorrowMainAttr:$hasBMA -Rebuild:$rebuildForm
			$script:borrowedFiles += $formFiles
			# Замер на 8.3.26: платформа помечает форму расширенной сразу при заимствовании,
			# даже если элементы не менялись. Флаг живёт в метаданных формы, не у владельца.
			Set-PropertyStateFlag $formFiles[0] "Form" $script:formatVersion
			if (-not $rebuildForm) { $borrowedCount++ }
		}

		# Borrow main attribute if requested
		if ($hasBMA -and $isCommonForm) {
			# У общей формы владельца нет — он выводится из типа основного реквизита
			$cfSrcFormXmlPath = $pi.SrcFormXml
			$cfDoc = New-Object System.Xml.XmlDocument
			$cfDoc.PreserveWhitespace = $true
			$cfDoc.Load($cfSrcFormXmlPath)
			$cfOwner = Resolve-CommonFormOwner $cfDoc.DocumentElement
			if (-not $cfOwner) {
				Info "  Основной реквизит общей формы не ссылается на объект — заимствуется только сам реквизит"
			} elseif ($cfOwner.Kind -eq 'Constants') {
				Borrow-FormConstants $cfSrcFormXmlPath $cfOwner.MainName
			} else {
				Borrow-ObjectShell $cfOwner.TypeName $cfOwner.ObjName
				if (Test-ObjectAdopted $cfOwner.TypeName $cfOwner.ObjName) {
					Borrow-MainAttribute $cfOwner.TypeName $cfOwner.ObjName $null $BorrowMainAttribute $cfSrcFormXmlPath
				}
			}
		} elseif ($hasBMA) {
			# Реквизиты заимствуются у объекта из типа основного реквизита: у формы обработки с
			# DocumentObject.X это X, и его нужно заимствовать — иначе форма не загрузится
			$srcFormXmlPath = $pi.SrcFormXml
			$maObj = @{ TypeName = $typeName; ObjName = $objName }
			if (Test-Path $srcFormXmlPath) {
				$maDoc = New-Object System.Xml.XmlDocument
				$maDoc.PreserveWhitespace = $true
				$maDoc.Load($srcFormXmlPath)
				$maObj = Resolve-MainAttributeObject $maDoc.DocumentElement $typeName $objName
			}
			if ($maObj.TypeName -eq $typeName -and $maObj.ObjName -eq $objName) {
				Borrow-MainAttribute $typeName $objName $formName $BorrowMainAttribute
			} else {
				Info "  Основной реквизит формы — $($maObj.TypeName).$($maObj.ObjName): реквизиты заимствуются у него"
				Borrow-ObjectShell $maObj.TypeName $maObj.ObjName
				if (Test-ObjectAdopted $maObj.TypeName $maObj.ObjName) {
					Borrow-MainAttribute $maObj.TypeName $maObj.ObjName $null $BorrowMainAttribute $srcFormXmlPath
				}
			}
		}
	} else {
		# --- Object borrowing (existing logic) ---
		$targetDir = Join-Path $extDir $dirName
		$targetFile = Join-Path $targetDir "${objName}.xml"

		# Уже заимствованный объект НЕ переписываем: в его XML лежат собственные реквизиты
		# расширения, заимствованные подобъекты и состояния, которые из источника не выводятся.
		# Повторный вызов — законный способ доделать модуль (-Module), а не переиздать заготовку.
		$src = $null
		$isNew = $false
		if (Test-ObjectAdopted $typeName $objName) {
			Info "Actualizing ${typeName}.${objName}..."
			$objName = Actualize-BorrowedObject $typeName $objName @{ Kind = 'Object' }
			$targetFile = Join-Path $targetDir "${objName}.xml"
		} elseif (Test-ObjectExists $typeName $objName) {
			Fail-OwnObjectConflict "$typeName.$objName"
		} else {
			$isNew = $true
			Info "Borrowing ${typeName}.${objName}..."

			$src = Read-SourceObject $typeName $objName
			Info "  Source UUID: $($src.Uuid)"

			$borrowedXml = Build-BorrowedObjectXml $typeName $objName $src.Uuid $src.Properties

			if (-not (Test-Path $targetDir)) {
				New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
			}

			$enc = New-Object System.Text.UTF8Encoding($true)
			[System.IO.File]::WriteAllText($targetFile, $borrowedXml, $enc)
			# Канон выгрузки: платформа помечает CommandInterface подсистемы расширенной сразу
			if ($typeName -eq 'Subsystem') { Set-PropertyStateFlag $targetFile 'CommandInterface' $script:formatVersion }
			Info "  Created: $targetFile"
		}

		if ($isNew) {
			Add-ToChildObjects $typeName $objName
			# Определяемый тип — с оболочками объектов своего состава, как у Конфигуратора
			if ($src -and $typeName -eq "DefinedType" -and $src.Properties.ContainsKey("__TypeXml")) {
				foreach ($rt in (Collect-ReferenceTypes @($src.Properties["__TypeXml"]))) {
					Borrow-ObjectShell $rt.TypeName $rt.ObjName
				}
			}
			$script:borrowedFiles += $targetFile
			$borrowedCount++
		}
		# У заимствованного раньше модуль создаётся при явном вызове по объекту (-Object): у типа с единственным
		# модулем — всегда, у прочих — по -Module. Массовый -Actualize модулей не добавляет (оболочки остаются без них)
		if (($isNew -or $Module -or $Object) -and -not $script:actBlocked["$typeName.$objName"]) {
			foreach ($kind in (Resolve-ModuleKinds $typeName)) {
				$script:borrowedFiles += (New-BorrowedModuleFile $typeName $objName $kind)
			}
		}
	}
}

# --- 14. (хвост) Обмен именами: объект, уведённый на временное имя, получает своё новое имя, даже если
# сам не был в области запуска — временное имя в расширении не остаётся
foreach ($sw in $script:swapPending.ToArray()) {
	if ($sw.Hierarchy) {
		$tmpLoc = Get-SubsystemLocation @($sw.Hierarchy)
		if (-not (Test-Path -LiteralPath $tmpLoc.ExtFile)) { continue }
		if ($script:nestedRenamed.ContainsKey($tmpLoc.Display)) { continue }
		Actualize-NestedSubsystem @{ Hierarchy = @($sw.Hierarchy) } | Out-Null
		continue
	}
	if ($script:objRenamed.ContainsKey("$($sw.TypeName).$($sw.Tmp)")) { continue }
	Actualize-BorrowedObject $sw.TypeName $sw.Tmp @{ Kind = 'Object' } | Out-Null
}

# --- 14a. Основные таблицы динамических списков заимствованных форм — оболочками ---
# Объект основной таблицы списка обязан быть в расширении («Неверно указана главная таблица
# динамического списка»), даже если форма принадлежит другому объекту. Для виртуальной таблицы или
# ТЧ (InformationRegister.Цены.SliceLast) — объект по первым двум сегментам. До шага 14b: оболочке
# справочника нужны и его владельцы.
foreach ($dl in $script:dynListForms) {
	if ($dl.MainTable -match '^(\w+)\.(\w+)(?:\.\w+)*$' -and $childTypeDirMap.ContainsKey($Matches[1])) {
		$mtKind = $Matches[1]; $mtName = $Matches[2]
		if (-not (Test-ObjectExists $mtKind $mtName)) {
			Info "Основная таблица динамического списка ${mtKind}.${mtName} — в расширение оболочкой"
			Borrow-ObjectShell $mtKind $mtName
		}
	}
}

# --- 14b. Владельцы заимствованных справочников ---
# Ссылка в <Owners> должна вести на объект, который в расширении есть: иначе платформа падает при
# загрузке (проверено — access violation, не сообщение об ошибке). Конфигуратор владельца
# заимствует (эталон Issue66Example7_1: вместе со справочником перенесён и его ПВХ-владелец).
# Проход общий и повторяется, пока находятся новые: у владельца может быть свой владелец.
$ownerPass = 0
while ($true) {
	$ownerPass++
	if ($ownerPass -gt 10) { break }
	$newOwners = @()
	foreach ($shell in (Get-ChildItem -Path $extDir -Filter "*.xml" -Recurse -File)) {
		$shellText = [System.IO.File]::ReadAllText($shell.FullName)
		if ($shellText -notmatch '<Owners>') { continue }
		foreach ($om in [regex]::Matches($shellText, '<xr:Item[^>]*>(\w+)\.(\w+)</xr:Item>')) {
			$oType = $om.Groups[1].Value; $oName = $om.Groups[2].Value
			if (-not $childTypeDirMap.ContainsKey($oType)) { continue }
			if (Test-ObjectExists $oType $oName) { continue }
			if ($newOwners | Where-Object { $_.T -eq $oType -and $_.N -eq $oName }) { continue }
			$newOwners += @{ T = $oType; N = $oName }
		}
	}
	if ($newOwners.Count -eq 0) { break }
	foreach ($ow in $newOwners) {
		$owSrcFile = Join-Path (Join-Path $cfgDir $childTypeDirMap[$ow.T]) "$($ow.N).xml"
		if (-not (Test-Path $owSrcFile)) {
			Warn "  Владелец $($ow.T).$($ow.N) не найден в источнике — ссылка останется висячей"
			continue
		}
		$owSrc = Read-SourceObject $ow.T $ow.N
		$owXml = Build-BorrowedObjectXml $ow.T $ow.N $owSrc.Uuid $owSrc.Properties
		$owDir = Join-Path $extDir $childTypeDirMap[$ow.T]
		if (-not (Test-Path $owDir)) { New-Item -ItemType Directory -Path $owDir -Force | Out-Null }
		$owFile = Join-Path $owDir "$($ow.N).xml"
		$owEnc = New-Object System.Text.UTF8Encoding($true)
		[System.IO.File]::WriteAllText($owFile, $owXml, $owEnc)
		Add-ToChildObjects $ow.T $ow.N
		$script:borrowedFiles += $owFile
		Info "  Auto-borrowed owner: $($ow.T).$($ow.N)"
	}
}

# --- 14c. Тильда у путей полей динамических списков заимствованных форм ---
# Запрос списка компилируется в контексте расширения, и что-то из него, чего там нет, делает
# невалидными все поля списка («Неверный путь к данным»). Конфигуратор такие пути пишет с тильдой —
# платформа разрешает их после наложения на основную конфигурацию. Тильду ставим, только если
# список не разрешится в расширении (Get-DynListQueryUnresolved): лишняя тильда безвредна, но первая
# выгрузка из базы её снимет — шум в истории файлов. У списка без ручного запроса поля — пути формы
# по основной таблице: проверяем их как запрос «ВЫБРАТЬ Т.Поле… ИЗ <таблица> КАК Т». Решаем здесь,
# по итоговому составу расширения (после 14a и 14b): реквизиты заимствуются уже после формы, в пакете —
# и соседними формами. Помечаются привязки, которые платформа проверяет при загрузке: *DataPath
# элементов (DataPath, FooterDataPath, RowPictureDataPath…) и <Field> в UseAlways; в форме и в
# BaseForm. Сам список (DataPath без поля) — как есть; пути отбора и оформления (dcsset:/dcscor:)
# не проверяются.
foreach ($dl in $script:dynListForms) {
	$dlText = [System.IO.File]::ReadAllText($dl.File, [System.Text.Encoding]::UTF8)
	if ($dl.Manual) {
		$dlQuery = $dl.Query
	} else {
		if (-not $dl.MainTable) { continue }
		$dlPathPat = '<(?:\w*DataPath|Field)>~?' + [regex]::Escape($dl.MainName) + '\.([^<]+)<'
		$dlFields = @([regex]::Matches($dlText, $dlPathPat) | ForEach-Object { "Т." + $_.Groups[1].Value } | Select-Object -Unique)
		if ($dlFields.Count -eq 0) { continue }
		$dlQuery = "ВЫБРАТЬ " + ($dlFields -join ", ") + " ИЗ $($dl.MainTable) КАК Т"
	}
	$dlUnresolved = @(Get-DynListQueryUnresolved $dlQuery)
	if ($dlUnresolved.Count -eq 0) { continue }
	$dlFieldPat = '(<(?:\w*DataPath|Field)>)(?=' + [regex]::Escape($dl.MainName) + '\.)'
	$script:dlCount = 0
	$dlText = [regex]::Replace($dlText, $dlFieldPat, { param($m) $script:dlCount++; $m.Groups[1].Value + '~' })
	if ($script:dlCount -gt 0) {
		[System.IO.File]::WriteAllText($dl.File, $dlText, (New-Object System.Text.UTF8Encoding($true)))
		$dlShown = ($dlUnresolved | Select-Object -First 5) -join ', '
		if ($dlUnresolved.Count -gt 5) { $dlShown += ", …" }
		$dlRel = $dl.File.Substring($extDir.Length).TrimStart('\', '/') -replace '\\', '/'
		Info "Поля динамического списка ($dlRel): пути с тильдой ($($script:dlCount)) — список использует то, чего нет в расширении ($dlShown); разрешатся после наложения"
	}
}

# --- 15. Save modified Configuration.xml ---
# Стиль исходника снимаем ДО записи: правка чужого файла наследует его BOM/EOL/заголовок
# (#44/#46/#47), новый файл получает канон выгрузки. Зеркало _detect_xml_style в py-порту.
$style = Detect-XmlStyle $extResolvedPath
$settings = New-Object System.Xml.XmlWriterSettings
$settings.Encoding = New-Object System.Text.UTF8Encoding($true)
$settings.Indent = $false
$settings.NewLineHandling = [System.Xml.NewLineHandling]::None
$memStream = New-Object System.IO.MemoryStream
$writer = [System.Xml.XmlWriter]::Create($memStream, $settings)
$script:xmlDoc.Save($writer)
$writer.Flush(); $writer.Close()
$text = [System.Text.Encoding]::UTF8.GetString($memStream.ToArray())
$memStream.Close()
$text = Finalize-XmlText $text $style
$writeBom = ($null -eq $style) -or $style.bom
[System.IO.File]::WriteAllText($extResolvedPath, $text, (New-Object System.Text.UTF8Encoding($writeBom)))
Info "Saved: $extResolvedPath"

# --- 16. Summary ---
Write-Host ""
Write-Host "=== cfe-borrow summary ==="
Write-Host "  Extension:  $extDir"
Write-Host "  Config:     $cfgDir"
Write-Host "  Borrowed:   $borrowedCount object(s)"
foreach ($f in $script:borrowedFiles) {
	Write-Host "    - $f"
}
Write-ActReport | Out-Null
# Заимствованное, которое не удалось сопоставить с источником (пересоздано, пропало), осталось как было —
# остальное применено, поэтому код 0, а не отказ; решение по ним — за человеком
if ($script:actUnresolved.Count -gt 0) {
	$shown = ($script:actUnresolved | Select-Object -First 5) -join ', '
	if ($script:actUnresolved.Count -gt 5) { $shown += ", …" }
	Warn "$($script:actUnresolved.Count) element(s) left unresolved ($shown): all other changes are applied; these need a decision"
}
exit 0
