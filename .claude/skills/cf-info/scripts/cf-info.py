#!/usr/bin/env python3
# cf-info v1.13 — Compact summary of 1C configuration root
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import os
import re
import sys
from collections import OrderedDict
from lxml import etree

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

# Регистронезависимый ввод — паритет с PS1: в PowerShell имена параметров и [ValidateSet]
# регистр не различают, в argparse совпадение точное.
def ci_parse_args(parser, argv=None):
    """parse_args по правилам PS: имена параметров и значения choices регистронезависимы."""
    argv = list(sys.argv[1:] if argv is None else argv)
    names = {s.lower(): s for a in parser._actions for s in a.option_strings}
    for i, tok in enumerate(argv):
        if tok.startswith('-') and tok.lower() in names:
            argv[i] = names[tok.lower()]
    # choices — зеркало [ValidateSet]; канонизируем ДО разбора, иначе argparse отвергнет регистр
    choice_map = {}
    for a in parser._actions:
        if a.choices:
            for s in a.option_strings:
                choice_map[s] = {str(c).lower(): c for c in a.choices}
    for i in range(len(argv) - 1):
        m = choice_map.get(argv[i])
        if m and argv[i + 1].lower() in m:
            argv[i + 1] = m[argv[i + 1].lower()]
    return parser.parse_args(argv)


# --- Argument parsing ---
parser = argparse.ArgumentParser(description="Analyze 1C configuration structure", allow_abbrev=False)
parser.add_argument("-ConfigPath", "-Path", required=True, help="Path to Configuration.xml or directory")
parser.add_argument("-Mode", choices=["overview", "brief", "full"], default="overview", help="Output mode")
parser.add_argument("-Section", "-Name", choices=["home-page"], default=None, help="Drill-down section (alias: -Name)")
parser.add_argument("-Limit", type=int, default=150, help="Max lines to show")
parser.add_argument("-Offset", type=int, default=0, help="Lines to skip")
parser.add_argument("-After", default="", help="Continue after the element named in the hint of a cut output")
parser.add_argument("-OutFile", default="", help="Write output to file")
args = ci_parse_args(parser)

# --- Output helper (collect all, paginate at the end) ---
lines_buf = []

def out(text=""):
    lines_buf.append(text)

# --- Resolve path ---
config_path = args.ConfigPath
if not os.path.isabs(config_path):
    config_path = os.path.join(os.getcwd(), config_path)

# Directory -> find Configuration.xml
if os.path.isdir(config_path):
    candidate = os.path.join(config_path, "Configuration.xml")
    if os.path.isfile(candidate):
        config_path = candidate
    else:
        print(f"[ERROR] No Configuration.xml found in directory: {config_path}")
        sys.exit(1)

if not os.path.isfile(config_path):
    print(f"[ERROR] File not found: {config_path}")
    sys.exit(1)

# --- Load XML ---
tree = etree.parse(config_path, etree.XMLParser(remove_blank_text=False))
xml_root = tree.getroot()
NS = {
    "md": "http://v8.1c.ru/8.3/MDClasses",
    "v8": "http://v8.1c.ru/8.1/data/core",
    "xr": "http://v8.1c.ru/8.3/xcf/readable",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "xs": "http://www.w3.org/2001/XMLSchema",
    "app": "http://v8.1c.ru/8.2/managed-application/core",
}

md_root = xml_root  # root is MetaDataObject itself
if etree.QName(md_root.tag).localname != "MetaDataObject":
    print("[ERROR] Not a valid 1C metadata XML file (no MetaDataObject root)")
    sys.exit(1)

cfg_node = md_root.find("md:Configuration", NS)
if cfg_node is None:
    print("[ERROR] No <Configuration> element found")
    sys.exit(1)

version = md_root.get("version", "")
props_node = cfg_node.find("md:Properties", NS)
child_obj_node = cfg_node.find("md:ChildObjects", NS)

# --- Helpers ---
def get_ml_text(node):
    if node is None:
        return ""
    item = node.find("v8:item/v8:content", NS)
    if item is not None and item.text:
        return item.text
    return ""

def get_prop_text(prop_name):
    n = props_node.find(f"md:{prop_name}", NS)
    if n is not None and n.text:
        return n.text
    return ""

def get_prop_ml(prop_name):
    n = props_node.find(f"md:{prop_name}", NS)
    return get_ml_text(n)

# --- Type name maps (canonical order, 46 types) ---
type_order = [
    "Language", "Subsystem", "StyleItem", "Style",
    "CommonPicture", "SessionParameter", "Role", "CommonTemplate",
    "FilterCriterion", "CommonModule", "CommonAttribute", "ExchangePlan",
    "XDTOPackage", "WebService", "HTTPService", "WSReference",
    "EventSubscription", "ScheduledJob", "SettingsStorage", "FunctionalOption",
    "FunctionalOptionsParameter", "DefinedType", "Bot", "PaletteColor", "CommonCommand", "CommandGroup",
    "Constant", "CommonForm", "Catalog", "Document",
    "DocumentNumerator", "Sequence", "DocumentJournal", "Enum",
    "Report", "DataProcessor", "InformationRegister", "AccumulationRegister",
    "ChartOfCharacteristicTypes", "ChartOfAccounts", "AccountingRegister",
    "ChartOfCalculationTypes", "CalculationRegister",
    "BusinessProcess", "Task", "ExternalDataSource", "IntegrationService",
]

type_ru_names = {
    "Language": "Языки", "Subsystem": "Подсистемы", "StyleItem": "Элементы стиля", "Style": "Стили",
    "CommonPicture": "Общие картинки", "SessionParameter": "Параметры сеанса", "Role": "Роли",
    "CommonTemplate": "Общие макеты", "FilterCriterion": "Критерии отбора", "CommonModule": "Общие модули",
    "Bot": "Боты",
    "CommonAttribute": "Общие реквизиты", "ExchangePlan": "Планы обмена", "XDTOPackage": "XDTO-пакеты",
    "WebService": "Веб-сервисы", "HTTPService": "HTTP-сервисы", "WSReference": "WS-ссылки",
    "EventSubscription": "Подписки на события", "ScheduledJob": "Регламентные задания",
    "SettingsStorage": "Хранилища настроек", "FunctionalOption": "Функциональные опции",
    "FunctionalOptionsParameter": "Параметры ФО", "DefinedType": "Определяемые типы",
    "CommonCommand": "Общие команды", "CommandGroup": "Группы команд", "Constant": "Константы",
    "CommonForm": "Общие формы", "Catalog": "Справочники", "Document": "Документы",
    "DocumentNumerator": "Нумераторы", "Sequence": "Последовательности", "DocumentJournal": "Журналы документов",
    "Enum": "Перечисления", "Report": "Отчёты", "DataProcessor": "Обработки",
    "InformationRegister": "Регистры сведений", "AccumulationRegister": "Регистры накопления",
    "ChartOfCharacteristicTypes": "ПВХ", "ChartOfAccounts": "Планы счетов",
    "AccountingRegister": "Регистры бухгалтерии", "ChartOfCalculationTypes": "ПВР",
    "CalculationRegister": "Регистры расчёта", "BusinessProcess": "Бизнес-процессы",
    "Task": "Задачи", "ExternalDataSource": "Внешние источники данных", "IntegrationService": "Сервисы интеграции",
}

# --- Read panel layout (Ext/ClientApplicationInterface.xml) ---
PANEL_NAMES = {
    "cbab57f2-a0f3-4f0a-89ea-4cb19570ab75": "Открытых",
    "b553047f-c9aa-4157-978d-448ecad24248": "Разделов",
    "13322b22-3960-4d68-93a6-fe2dd7f28ca3": "Избранного",
    "c933ac92-92cd-459d-81cc-e0c8a83ced99": "История",
    "b2735bd3-d822-4430-ba59-c9e869693b24": "Функций",
}
CAI_NS = "http://v8.1c.ru/8.2/managed-application/core"

def get_panels_layout():
    cfg_dir = os.path.dirname(config_path)
    cai_path = os.path.join(cfg_dir, "Ext", "ClientApplicationInterface.xml")
    if not os.path.isfile(cai_path):
        return None
    try:
        cai_tree = etree.parse(cai_path)
    except Exception:
        return None
    cai_root = cai_tree.getroot()
    layout = {"top": [], "left": [], "right": [], "bottom": [], "declared": []}
    for side in ("top", "left", "right", "bottom"):
        for side_el in cai_root.findall(f"{{{CAI_NS}}}{side}"):
            slot = []
            for u in side_el.iter(f"{{{CAI_NS}}}uuid"):
                key = (u.text or "").strip()
                slot.append(PANEL_NAMES.get(key, f"?{key}"))
            if slot:
                layout[side].append(slot)
    for pd in cai_root.findall(f"{{{CAI_NS}}}panelDef"):
        key = pd.get("id", "")
        layout["declared"].append(PANEL_NAMES.get(key, f"?{key}"))
    return layout

def format_layout_slots(slots):
    if not slots:
        return ""
    parts = []
    for slot in slots:
        if len(slot) == 1:
            parts.append(slot[0])
        else:
            parts.append("Стек(" + ", ".join(slot) + ")")
    return " | ".join(parts)

panel_layout = get_panels_layout()

# --- Read home page layout (Ext/HomePageWorkArea.xml) ---
HP_NS = "http://v8.1c.ru/8.3/xcf/extrnprops"
XR_NS_HP = "http://v8.1c.ru/8.3/xcf/readable"

def get_home_page_layout():
    cfg_dir = os.path.dirname(config_path)
    hp_path = os.path.join(cfg_dir, "Ext", "HomePageWorkArea.xml")
    if not os.path.isfile(hp_path):
        return None
    try:
        hp_tree = etree.parse(hp_path)
    except Exception:
        return None
    hp_root = hp_tree.getroot()
    result = {"template": "", "left": [], "right": []}
    tn = hp_root.find(f"{{{HP_NS}}}WorkingAreaTemplate")
    if tn is not None and tn.text:
        result["template"] = tn.text.strip()
    # Шаблон OneColumn хранит единственную колонку в <Column>
    for col_name, key in (("Column", "left"), ("LeftColumn", "left"), ("RightColumn", "right")):
        col = hp_root.find(f"{{{HP_NS}}}{col_name}")
        if col is None:
            continue
        items = []
        for it in col.findall(f"{{{HP_NS}}}Item"):
            f = it.find(f"{{{HP_NS}}}Form")
            h = it.find(f"{{{HP_NS}}}Height")
            vis = it.find(f"{{{HP_NS}}}Visibility")
            common = True
            roles = []
            if vis is not None:
                cn = vis.find(f"{{{XR_NS_HP}}}Common")
                if cn is not None and cn.text:
                    common = cn.text.strip() == "true"
                for v in vis.findall(f"{{{XR_NS_HP}}}Value"):
                    roles.append({"name": v.get("name", ""), "value": (v.text or "").strip() == "true"})
            items.append({
                "form": (f.text or "").strip() if f is not None else "",
                "height": int((h.text or "10").strip()) if h is not None else 10,
                "common": common,
                "roles": roles,
            })
        result[key] = items
    return result

home_page = get_home_page_layout()

# --- Support state (Ext/ParentConfigurations.bin) ---
# Decodes the 1C support-state file. See docs/1c-support-state-spec.md.
# Returns None on absent/error; else dict: state='absent'|'removed'|'parsed',
#   g (0=editing on, 1=off), k (vendor configs), vendors [{vendor,name,version}],
#   counts [locked, editable, removed] by f1 — record tally (k>1 counts each
#   vendor block separately); only computed when g==0.
def read_support_state(bin_path):
    try:
        if not os.path.isfile(bin_path):
            return {"state": "absent"}
        data = open(bin_path, "rb").read()
        if len(data) <= 32:
            return {"state": "removed"}
        if data[:3] == b"\xef\xbb\xbf":
            data = data[3:]
        text = data.decode("utf-8", "replace")
        h = re.match(r"\{6,(\d+),(\d+),", text)
        if not h:
            return None
        g = int(h.group(1))
        k = int(h.group(2))
        if k == 0:
            return {"state": "removed"}
        vendors = []
        for m in re.finditer(r'"((?:[^"]|"")*)","((?:[^"]|"")*)","((?:[^"]|"")*)",\d+,', text):
            vendors.append({
                "version": m.group(1).replace('""', '"'),
                "vendor": m.group(2).replace('""', '"'),
                "name": m.group(3).replace('""', '"'),
            })
        counts = None
        if g == 0:
            counts = [0, 0, 0]
            for m in re.finditer(r"([0-2]),0,[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", text):
                counts[int(m.group(1))] += 1
        return {"state": "parsed", "g": g, "k": k, "vendors": vendors, "counts": counts}
    except Exception:
        return None

def get_support_lines():
    config_dir = os.path.dirname(config_path)
    bin_path = os.path.join(config_dir, "Ext", "ParentConfigurations.bin")
    st = read_support_state(bin_path)
    res = []
    if not st or st["state"] == "absent":
        if cfg_ext_purpose:
            res.append("Поддержка:      расширение (CFE), правки свободны")
        else:
            res.append("Поддержка:      не на поддержке (своя конфигурация)")
        return res
    if st["state"] == "removed":
        res.append("Поддержка:      снята с поддержки полностью")
        return res
    res.append("Поддержка:      на поддержке")
    if st["g"] == 0:
        res.append("  Возможность изменения: включена")
        res.append(f"  Объектов: на замке {st['counts'][0]} / редактируется {st['counts'][1]} / снято {st['counts'][2]}")
    else:
        res.append("  Возможность изменения: выключена — вся конфигурация read-only (правки заблокированы)")
    res.append(f"  Конфигураций поставщика: {st['k']}")
    if st["k"] > 1:
        for v in st["vendors"]:
            res.append(f"  Поставщик: {v['vendor']} — {v['name']} {v['version']}")
    return res

def format_home_page_item(it, detailed):
    badges = [f"h={it['height']}"]
    if not it["common"]:
        badges.append("скрыта")
    if it["roles"]:
        badges.append(f"роли: {len(it['roles'])}" if detailed else f"+{len(it['roles'])} ролей")
    tail = f" ({', '.join(badges)})" if badges else ""
    return f"    {it['form']}{tail}"

# --- Count objects in ChildObjects ---
object_counts = OrderedDict()
total_objects = 0

if child_obj_node is not None:
    for child in child_obj_node:
        if not isinstance(child.tag, str):
            continue  # skip comments/PIs
        type_name = etree.QName(child.tag).localname
        if type_name not in object_counts:
            object_counts[type_name] = 0
        object_counts[type_name] += 1
        total_objects += 1

# --- Read key properties ---
cfg_name = get_prop_text("Name")
cfg_synonym = get_prop_ml("Synonym")
cfg_version = get_prop_text("Version")
cfg_vendor = get_prop_text("Vendor")
cfg_compat = get_prop_text("CompatibilityMode")
cfg_ext_compat = get_prop_text("ConfigurationExtensionCompatibilityMode")
cfg_ext_purpose = get_prop_text("ConfigurationExtensionPurpose")
cfg_default_run = get_prop_text("DefaultRunMode")
cfg_script = get_prop_text("ScriptVariant")
cfg_default_lang = get_prop_text("DefaultLanguage")
cfg_data_lock = get_prop_text("DataLockControlMode")
dash = "\u2014"
cfg_modality = get_prop_text("ModalityUseMode")
cfg_intf_compat = get_prop_text("InterfaceCompatibilityMode")
cfg_auto_num = get_prop_text("ObjectAutonumerationMode")
cfg_sync_calls = get_prop_text("SynchronousPlatformExtensionAndAddInCallUseMode")
cfg_db_spaces = get_prop_text("DatabaseTablespacesUseMode")
cfg_window_mode = get_prop_text("MainClientApplicationWindowMode")

# --- BRIEF mode ---
if args.Mode == "brief" and not args.Section:
    syn_part = f' {dash} "{cfg_synonym}"' if cfg_synonym else ""
    ver_part = f" v{cfg_version}" if cfg_version else ""
    compat_part = f" | {cfg_compat}" if cfg_compat else ""
    out(f"Конфигурация: {cfg_name}{syn_part}{ver_part} | {total_objects} объектов{compat_part}")

# --- OVERVIEW mode ---
if args.Mode == "overview" and not args.Section:
    syn_part = f' {dash} "{cfg_synonym}"' if cfg_synonym else ""
    ver_part = f" v{cfg_version}" if cfg_version else ""
    out(f"=== Конфигурация: {cfg_name}{syn_part}{ver_part} ===")
    out()

    # Key properties
    out(f"Формат:         {version}")
    if cfg_vendor:
        out(f"Поставщик:      {cfg_vendor}")
    if cfg_version:
        out(f"Версия:         {cfg_version}")
    for ln in get_support_lines():
        out(ln)
    out(f"Совместимость:  {cfg_compat}")
    out(f"Режим запуска:  {cfg_default_run}")
    out(f"Язык скриптов:  {cfg_script}")
    out(f"Язык:           {cfg_default_lang}")
    out(f"Блокировки:     {cfg_data_lock}")
    out(f"Модальность:    {cfg_modality}")
    out(f"Интерфейс:      {cfg_intf_compat}")
    out()

    if panel_layout and any(panel_layout[s] for s in ("top", "left", "right", "bottom")):
        out("--- Раскладка панелей ---")
        for s in ("top", "left", "right", "bottom"):
            if panel_layout[s]:
                out(f"  {s.ljust(7)} {format_layout_slots(panel_layout[s])}")
        out()

    # Home page (brief summary)
    if home_page:
        out("--- Начальная страница ---")
        out(f"  Шаблон: {home_page['template']}")
        if home_page["template"] == "OneColumn":
            out(f"  Column: {len(home_page['left'])}  (детали: -Section home-page)")
        else:
            out(f"  LeftColumn: {len(home_page['left'])}, RightColumn: {len(home_page['right'])}  (детали: -Section home-page)")
        out()

    # Object counts table
    out(f"--- Состав ({total_objects} объектов) ---")
    out()
    max_type_len = 0
    for type_name in type_order:
        if type_name in object_counts:
            ru_name = type_ru_names.get(type_name, type_name)
            if len(ru_name) > max_type_len:
                max_type_len = len(ru_name)
    if max_type_len < 10:
        max_type_len = 10

    for type_name in type_order:
        if type_name in object_counts:
            count = object_counts[type_name]
            ru_name = type_ru_names.get(type_name, type_name)
            padded = ru_name.ljust(max_type_len)
            out(f"  {padded}  {count}")

# --- FULL mode ---
# --- Drill-down: -Section home-page ---
if args.Section == "home-page":
    if not home_page:
        out("Файл Ext/HomePageWorkArea.xml не найден")
    else:
        out(f"=== Начальная страница: {cfg_name} ===")
        out()
        out(f"Шаблон: {home_page['template']}")
        out()
        # У OneColumn единственная колонка — <Column>; подписи — XML-имена, как их ждёт платформа
        sides = (("Column", "left"),) if home_page["template"] == "OneColumn" else (("LeftColumn", "left"), ("RightColumn", "right"))
        for col_lbl, col_key in sides:
            items = home_page[col_key]
            if not items:
                out(f"{col_lbl}: —")
                out()
                continue
            out(f"{col_lbl} ({len(items)}):")
            for it in items:
                out(format_home_page_item(it, True))
                for r in it["roles"]:
                    rval = "true" if r["value"] else "false"
                    out(f"      {r['name']}: {rval}")
            out()

if args.Mode == "full" and not args.Section:
    syn_part = f' {dash} "{cfg_synonym}"' if cfg_synonym else ""
    ver_part = f" v{cfg_version}" if cfg_version else ""
    out(f"=== Конфигурация: {cfg_name}{syn_part}{ver_part} ===")
    out()

    # --- Section: Identification ---
    out("--- Идентификация ---")
    out(f"UUID:           {cfg_node.get('uuid', '')}")
    out(f"Имя:            {cfg_name}")
    if cfg_synonym:
        out(f"Синоним:        {cfg_synonym}")
    cfg_comment = get_prop_text("Comment")
    if cfg_comment:
        out(f"Комментарий:    {cfg_comment}")
    cfg_prefix = get_prop_text("NamePrefix")
    if cfg_prefix:
        out(f"Префикс:        {cfg_prefix}")
    if cfg_vendor:
        out(f"Поставщик:      {cfg_vendor}")
    if cfg_version:
        out(f"Версия:         {cfg_version}")
    for ln in get_support_lines():
        out(ln)
    cfg_update_addr = get_prop_text("UpdateCatalogAddress")
    if cfg_update_addr:
        out(f"Каталог обн.:   {cfg_update_addr}")
    out()

    # --- Section: Modes ---
    out("--- Режимы работы ---")
    out(f"Формат:              {version}")
    out(f"Совместимость:       {cfg_compat}")
    out(f"Совм. расширений:    {cfg_ext_compat}")
    out(f"Режим запуска:       {cfg_default_run}")
    out(f"Язык скриптов:       {cfg_script}")
    out(f"Блокировки:          {cfg_data_lock}")
    out(f"Автонумерация:       {cfg_auto_num}")
    out(f"Модальность:         {cfg_modality}")
    out(f"Синхр. вызовы:       {cfg_sync_calls}")
    out(f"Интерфейс:           {cfg_intf_compat}")
    out(f"Табл. пространства:  {cfg_db_spaces}")
    out(f"Режим окна:          {cfg_window_mode}")
    out()

    # --- Section: Language, roles, purposes ---
    out("--- Назначение ---")
    out(f"Язык по умолч.:  {cfg_default_lang}")

    # UsePurposes
    purpose_node = props_node.find("md:UsePurposes", NS)
    if purpose_node is not None:
        purposes = []
        for val in purpose_node.findall("v8:Value", NS):
            if val.text:
                purposes.append(val.text)
        if purposes:
            out(f"Назначения:      {', '.join(purposes)}")

    # DefaultRoles
    roles_node = props_node.find("md:DefaultRoles", NS)
    if roles_node is not None:
        roles = []
        for item in roles_node.findall("xr:Item", NS):
            if item.text:
                roles.append(item.text)
        if roles:
            out(f"Роли по умолч.:  {len(roles)}")
            for r in roles:
                out(f"  - {r}")

    # Booleans
    use_mf = get_prop_text("UseManagedFormInOrdinaryApplication")
    use_of = get_prop_text("UseOrdinaryFormInManagedApplication")
    out(f"Управл.формы в обычн.: {use_mf}")
    out(f"Обычн.формы в управл.: {use_of}")
    out()

    # --- Section: Panel layout ---
    if panel_layout:
        out("--- Раскладка панелей ---")
        for s in ("top", "left", "right", "bottom"):
            slots = panel_layout[s]
            if slots:
                out(f"  {s.ljust(7)} {format_layout_slots(slots)}")
            else:
                out(f"  {s.ljust(7)} —")
        if panel_layout["declared"]:
            out(f"  объявлено: {', '.join(panel_layout['declared'])}")
        out()

    # --- Section: Home page (brief summary) ---
    if home_page:
        out("--- Начальная страница ---")
        out(f"  Шаблон: {home_page['template']}")
        if home_page["template"] == "OneColumn":
            out(f"  Column: {len(home_page['left'])}  (детали: -Section home-page)")
        else:
            out(f"  LeftColumn: {len(home_page['left'])}, RightColumn: {len(home_page['right'])}  (детали: -Section home-page)")
        out()

    # --- Section: Storages & default forms ---
    out("--- Хранилища и формы по умолчанию ---")
    storage_props = [
        "CommonSettingsStorage", "ReportsUserSettingsStorage", "ReportsVariantsStorage",
        "FormDataSettingsStorage", "DynamicListsUserSettingsStorage", "URLExternalDataStorage",
    ]
    for sp in storage_props:
        val = get_prop_text(sp)
        if val:
            out(f"  {sp}: {val}")
    form_props = [
        "DefaultReportForm", "DefaultReportVariantForm", "DefaultReportSettingsForm",
        "DefaultReportAppearanceTemplate", "DefaultDynamicListSettingsForm", "DefaultSearchForm",
        "DefaultDataHistoryChangeHistoryForm", "DefaultDataHistoryVersionDataForm",
        "DefaultDataHistoryVersionDifferencesForm", "DefaultCollaborationSystemUsersChoiceForm",
        "DefaultConstantsForm", "DefaultInterface", "DefaultStyle",
    ]
    for fp in form_props:
        val = get_prop_text(fp)
        if val:
            out(f"  {fp}: {val}")
    out()

    # --- Section: Info ---
    cfg_brief = get_prop_ml("BriefInformation")
    cfg_detail = get_prop_ml("DetailedInformation")
    cfg_copyright = get_prop_ml("Copyright")
    cfg_vendor_addr = get_prop_ml("VendorInformationAddress")
    cfg_info_addr = get_prop_ml("ConfigurationInformationAddress")
    if cfg_brief or cfg_detail or cfg_copyright or cfg_vendor_addr or cfg_info_addr:
        out("--- Информация ---")
        if cfg_brief:
            out(f"Краткая:         {cfg_brief}")
        if cfg_detail:
            out(f"Подробная:       {cfg_detail}")
        if cfg_copyright:
            out(f"Copyright:       {cfg_copyright}")
        if cfg_vendor_addr:
            out(f"Сайт поставщика: {cfg_vendor_addr}")
        if cfg_info_addr:
            out(f"Адрес информ.:   {cfg_info_addr}")
        out()

    # --- Section: Mobile functionalities ---
    mobile_func = props_node.find("md:UsedMobileApplicationFunctionalities", NS)
    if mobile_func is not None:
        enabled_funcs = []
        disabled_funcs = []
        for func in mobile_func.findall("app:functionality", NS):
            f_name = func.find("app:functionality", NS)
            f_use = func.find("app:use", NS)
            if f_name is not None and f_use is not None:
                if f_use.text == "true":
                    enabled_funcs.append(f_name.text or "")
                else:
                    disabled_funcs.append(f_name.text or "")
        total_func = len(enabled_funcs) + len(disabled_funcs)
        out(f"--- Мобильные функциональности ({total_func}, включено: {len(enabled_funcs)}) ---")
        for f in enabled_funcs:
            out(f"  [+] {f}")
        for f in disabled_funcs:
            out(f"  [-] {f}")
        out()

    # --- Section: InternalInfo ---
    internal_info = cfg_node.find("md:InternalInfo", NS)
    if internal_info is not None:
        contained = internal_info.findall("xr:ContainedObject", NS)
        out(f"--- InternalInfo ({len(contained)} ContainedObject) ---")
        for co in contained:
            class_id_node = co.find("xr:ClassId", NS)
            object_id_node = co.find("xr:ObjectId", NS)
            class_id = class_id_node.text if class_id_node is not None else ""
            object_id = object_id_node.text if object_id_node is not None else ""
            out(f"  {class_id} -> {object_id}")
        out()

    # --- Section: ChildObjects (full list) ---
    out(f"--- Состав ({total_objects} объектов) ---")
    out()

    for type_name in type_order:
        if type_name not in object_counts:
            continue
        count = object_counts[type_name]
        ru_name = type_ru_names.get(type_name, type_name)
        out(f"  {ru_name} ({type_name}): {count}")

        # Collect names for this type
        if child_obj_node is not None:
            for child in child_obj_node:
                if not isinstance(child.tag, str):
                    continue
                if etree.QName(child.tag).localname == type_name:
                    out(f"    {child.text or ''}")

# --- Pagination and output ---
# ── Paging by element name: a cut output ends with the ready command "continue after X", -After X takes it back ──

def paging_indent(t):
    # a "--- Section ---" heading stands above unindented lines
    if re.match(r'^---.*---$', t.strip()):
        return -1
    return len(t) - len(t.lstrip())


def paging_name(t):
    s = t.strip()
    if t[:1].isspace():
        s = re.split(r'\s{2,}|\s*\(|:|\s+[—→]\s', s)[0]
    else:
        s = re.sub(r'^(=+|-+)\s*', '', s)
        s = re.sub(r'^([^:]+):.*$', r'\1', s)
    s = re.sub(r'\s*(=+|-+)$', '', s)
    s = re.sub(r'\s*\(.*$', '', s)
    return s.rstrip(':').strip()


def paging_parent(all_lines, i):
    # nearest line above with a smaller indent, -1 for a top-level line
    ind = paging_indent(all_lines[i])
    if ind < 0:
        return -1
    for k in range(i - 1, -1, -1):
        p = all_lines[k]
        if p.strip() and paging_indent(p) < ind:
            return k
    return -1


def paging_key(all_lines, i):
    name = paging_name(all_lines[i])
    p = paging_parent(all_lines, i)
    return name if p < 0 else paging_name(all_lines[p]) + "/" + name


def find_paging_start(all_lines, after):
    el = after.split('/')[-1]
    fallback = -1
    for k, t in enumerate(all_lines):
        if not t.strip() or paging_name(t) != el:
            continue
        if paging_key(all_lines, k) == after:
            return k + 1
        if fallback < 0 and '/' not in after:
            fallback = k + 1
    return fallback


def paging_footer(all_lines, start, shown_to, command):
    # shown_to: index of the first hidden line
    last = shown_to - 1
    while last >= start and not all_lines[last].strip():
        last -= 1
    first = shown_to
    while first < len(all_lines) and not all_lines[first].strip():
        first += 1
    hidden = []
    level = -1 if any(t.strip() and paging_indent(t) < 0 for t in all_lines) else 0
    if first < len(all_lines):
        p = paging_parent(all_lines, first)
        if p >= 0:
            hidden.append(paging_name(all_lines[p]) + " (продолжение)")
            level = paging_indent(all_lines[p])
    # hidden section headings at the level of the interrupted one and above
    for k in range(first, len(all_lines)):
        t = all_lines[k]
        if not t.strip():
            continue
        ind = paging_indent(t)
        if ind > level:
            continue
        n = k + 1
        while n < len(all_lines) and not all_lines[n].strip():
            n += 1
        if ind < 0 or (ind == 0 and level == 0) or (n < len(all_lines) and paging_indent(all_lines[n]) > ind):
            hidden.append(paging_name(t))
    more = ""
    if len(hidden) > 12:
        more = f", и ещё разделов: {len(hidden) - 12}"
        hidden = hidden[:12]
    anchor = paging_key(all_lines, last) if last >= 0 else ""
    return [
        "",
        f"! ВЫВОД НЕПОЛНЫЙ: показаны строки {start + 1}-{shown_to} из {len(all_lines)}. Не показано: {', '.join(hidden)}{more}.",
        f"! Продолжить вывод с элемента «{anchor}» - выполни:",
        f'{command} -After "{anchor}"',
    ]


def paging_command(script, pairs):
    parts = [f'python "{os.path.abspath(script)}"']
    for flag, value in pairs:
        if value is None or value == "" or value is False:
            continue
        parts.append(flag if value is True else f'{flag} "{value}"')
    return " ".join(parts)


paging_cmd = paging_command(__file__, [("-ConfigPath", args.ConfigPath), ("-Mode", args.Mode if args.Mode != "overview" else ""),
                                      ("-Section", args.Section), ("-Limit", args.Limit if args.Limit != 150 else "")])

total = len(lines_buf)
if args.After:
    start_at = find_paging_start(lines_buf, args.After)
    if start_at < 0:
        heads = [paging_name(t) for t in lines_buf if t.strip() and not t[:1].isspace()]
        print(f"[ERROR] '{args.After}' not found in output. Sections: {', '.join(heads)}")
        sys.exit(1)
    args.Offset = start_at
if args.Offset > 0 or args.Limit < total:
    start = min(args.Offset, total)
    end = min(start + args.Limit, total)
    page = lines_buf[start:end]
    result = "\n".join(page)
    if end < total:
        result += "\n" + "\n".join(paging_footer(lines_buf, start, end, paging_cmd))
else:
    result = "\n".join(lines_buf)

print(result)

if args.OutFile:
    out_file = args.OutFile
    if not os.path.isabs(out_file):
        out_file = os.path.join(os.getcwd(), out_file)
    with open(out_file, "w", encoding="utf-8-sig") as f:
        f.write(result)
    print(f"\nWritten to: {out_file}")
