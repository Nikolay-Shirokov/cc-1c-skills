#!/usr/bin/env python3
# meta-edit v1.79 — Edit existing 1C metadata object XML
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from lxml import etree

# --- Булевы флаги DSL: прощающий ввод ---
# Флаг строкой или числом — однозначная ошибка автора JSON: true|да|истина|1 / false|нет|ложь|0 (без
# регистра; 1/0 — и числом) приводим к bool молча. Иное — ошибка без записи: молчаливое «false» из «yes»
# хуже отказа. Без общего читателя порты расходились: PS (-eq) принимал "false", py (is) — нет.
def to_dsl_bool(value, key, default):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        t = value.strip().lower()
        if t in ('true', 'да', 'истина', '1'):
            return True
        if t in ('false', 'нет', 'ложь', '0'):
            return False
    elif isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
    shown = f'"{value}"' if isinstance(value, str) else f"{value}"
    print(f"[ERROR] {key} = {shown}: expected true or false", file=sys.stderr)
    sys.exit(1)


def get_dsl_bool(obj, keys, default):
    """Первый найденный ключ из keys (синонимы, без регистра) → to_dsl_bool; не dict / нет ключа → default."""
    if not isinstance(obj, dict):
        return default
    for k in keys:
        for actual in obj:
            if isinstance(actual, str) and actual.lower() == k.lower():
                return to_dsl_bool(obj[actual], k, default)
    return default


# Регистронезависимый ввод — паритет с PS1: в PowerShell имена параметров и [ValidateSet]
# регистр не различают, в argparse совпадение точное.

def parse_json_input(text, source, expected=None, inline=False):
    """Разбор пользовательского JSON: одна строка в stderr вместо traceback (issue #80).

    expected заполняем только для полиморфного входа: у файла подсказка
    была бы наполнителем — имя файла и текст парсера самодостаточны. inline печатает ещё и то,
    что доехало: у файла такого вопроса нет, он лежит на диске и его видно целиком.

    Импорты внутри тела: копия функции живёт в навыках с разными именами модулей
    (skd-decompile импортирует json локально как _json), а тело обязано быть одинаковым.
    """
    import json as _pj
    import sys as _psys
    try:
        if not str(text).strip():
            raise ValueError("input is empty")
        return _pj.loads(text)
    except ValueError as exc:
        what = "%s expects %s" % (source, expected) if expected else "Invalid JSON in %s" % source
        if inline:
            got = " ".join(str(text).split())
            label = "got"
            if not got:
                got = "(empty)"
            elif len(got) > 60:
                label = "got (first 60 chars)"
                got = got[:60]
            what = "%s, %s: %s" % (what, label, got)
        print("[ERROR] %s (%s)" % (what, exc), file=_psys.stderr)
        _psys.exit(1)


def read_json_file(path):
    """Чтение входного JSON-файла с кодировкой из BOM (issue #80).

    BOM — объявление самого файла, поэтому ему верим; без BOM ждём строгий UTF-8. Кодовую
    страницу не подбираем: угаданное имя уехало бы в метаданные молча.
    """
    import os as _pos
    import sys as _psys
    if not _pos.path.exists(path):
        print("[ERROR] File not found: %s" % path, file=_psys.stderr)
        _psys.exit(1)
    if _pos.path.isdir(path):
        print("[ERROR] Expected a JSON file, got a directory: %s" % path, file=_psys.stderr)
        _psys.exit(1)
    with open(path, "rb") as _fh:
        data = _fh.read()
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8")
    if data[:2] == b"\xff\xfe":
        return data[2:].decode("utf-16-le")
    if data[:2] == b"\xfe\xff":
        return data[2:].decode("utf-16-be")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        print("[ERROR] %s is not valid UTF-8: %s - save the file as UTF-8, or add a BOM if it is UTF-16"
              % (path, exc), file=_psys.stderr)
        _psys.exit(1)


class CIDict(dict):
    # Ключи храним КАК ЕСТЬ: часть из них — имена объектов (табличные части, стандартные
    # реквизиты), они попадают в XML. Регистронезависим только поиск. Порядок вставки
    # сохраняется — от него зависит порядок эмиссии.
    def _actual(self, key):
        if not isinstance(key, str) or dict.__contains__(self, key):
            return key
        ci = self.__dict__.get('_ci')
        if ci is None or len(ci) != len(self):
            ci = {k.lower(): k for k in self if isinstance(k, str)}
            self.__dict__['_ci'] = ci
        return ci.get(key.lower(), key)

    def __getitem__(self, key):
        return dict.__getitem__(self, self._actual(key))

    def __contains__(self, key):
        return dict.__contains__(self, self._actual(key))

    def get(self, key, default=None):
        return dict.get(self, self._actual(key), default)

    def pop(self, key, *default):
        return dict.pop(self, self._actual(key), *default)

    def __setitem__(self, key, value):
        # запись по ключу, отличающемуся регистром, обновляет существующий, а не плодит дубль
        dict.__setitem__(self, self._actual(key), value)

def ci_json(obj):
    """Рекурсивно оборачивает разобранный JSON: словари → CIDict, списки обходятся."""
    if isinstance(obj, dict):
        return CIDict((k, ci_json(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return [ci_json(v) for v in obj]
    return obj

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



# ============================================================
# Support guard (Ext/ParentConfigurations.bin) — see docs/1c-support-state-spec.md
# Blocks edits of vendor objects "на замке" / read-only configs. Trigger = bin
# present; reaction from .v8-project.json editingAllowedCheck (deny|warn|off,
# default deny). Never throws (except sys.exit on deny) — errors degrade to allow.
# ============================================================

def _sg_root_uuid(xml_path):
    if not os.path.isfile(xml_path):
        return None
    try:
        mx = etree.parse(xml_path).getroot()
        for child in mx:
            if isinstance(child.tag, str) and child.get("uuid"):
                return child.get("uuid")
    except Exception:
        return None
    return None


def _sg_is_external_root(xml_path):
    if not os.path.isfile(xml_path):
        return False
    try:
        mx = etree.parse(xml_path).getroot()
        for child in mx:
            if isinstance(child.tag, str):
                return child.tag.split("}")[-1] in ("ExternalDataProcessor", "ExternalReport")
    except Exception:
        return False
    return False

def _sg_find_v8project(start_dir):
    d = start_dir
    for _ in range(20):
        if not d:
            break
        pj = os.path.join(d, ".v8-project.json")
        if os.path.isfile(pj):
            return pj
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def _sg_get_edit_mode(cfg_dir):
    try:
        pj = _sg_find_v8project(os.getcwd()) or _sg_find_v8project(os.path.abspath(cfg_dir))
        if not pj:
            return "deny"
        proj = json.loads(open(pj, encoding="utf-8-sig").read())
        # configSrc — от каталога .v8-project.json, а не от рабочего каталога: иначе из подкаталога
        # проекта база не сопоставляется и берётся правило проекта. Пути — настоящие (realpath):
        # на macOS /var — ссылка на /private/var, и getcwd с путём аргумента иначе не совпадут.
        proj_dir = os.path.dirname(pj)
        cfg_full = os.path.normcase(os.path.realpath(cfg_dir)).rstrip("\\/")
        for db in proj.get("databases", []):
            src = db.get("configSrc")
            if src:
                src_full = os.path.normcase(os.path.realpath(os.path.join(proj_dir, src))).rstrip("\\/")
                if cfg_full == src_full or cfg_full.startswith(src_full + os.sep):
                    if db.get("editingAllowedCheck"):
                        return db["editingAllowedCheck"]
        if proj.get("editingAllowedCheck"):
            return proj["editingAllowedCheck"]
        return "deny"
    except Exception:
        return "deny"


def assert_edit_allowed(target_path, require):
    try:
        rp = os.path.abspath(target_path)
        # Autonomous external object (EPF/ERF): never part of a config on support (issue #39).
        if _sg_is_external_root(rp):
            return
        elem_uuid = _sg_root_uuid(rp)
        cfg_dir = None
        bin_path = None
        d = rp if os.path.isdir(rp) else os.path.dirname(rp)
        for _ in range(12):
            if not d:
                break
            if _sg_is_external_root(d + ".xml"):
                return
            if not elem_uuid:
                elem_uuid = _sg_root_uuid(d + ".xml")
            if not cfg_dir:
                cand = os.path.join(d, "Ext", "ParentConfigurations.bin")
                if os.path.exists(cand) or os.path.exists(os.path.join(d, "Configuration.xml")):
                    cfg_dir = d
                    bin_path = cand
            if elem_uuid and cfg_dir:
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        if not elem_uuid and cfg_dir:
            elem_uuid = _sg_root_uuid(os.path.join(cfg_dir, "Configuration.xml"))
        if not bin_path or not os.path.exists(bin_path):
            return
        data = open(bin_path, "rb").read()
        if len(data) <= 32:
            return
        if data[:3] == b"\xef\xbb\xbf":
            data = data[3:]
        text = data.decode("utf-8", "replace")
        h = re.match(r"\{6,(\d+),(\d+),", text)
        if not h:
            return
        g = int(h.group(1))
        k = int(h.group(2))
        if k == 0:
            return
        best = None
        if elem_uuid:
            for m in re.finditer(r"([0-2]),0," + re.escape(elem_uuid.lower()), text):
                f1 = int(m.group(1))
                if best is None or f1 < best:
                    best = f1
        blocked = False
        code = ""
        reason = ""
        if g == 1:
            blocked = True
            code = "capability-off"
            reason = "возможность изменения конфигурации выключена (вся конфигурация read-only)"
        elif require == "removed":
            if best is not None and best != 2:
                blocked = True
                code = "not-removed"
                reason = "объект не снят с поддержки — удаление сломает обновления"
        else:
            if best is not None and best == 0:
                blocked = True
                code = "locked"
                reason = "объект на замке — редактирование сломает обновления"
        if not blocked:
            return
        mode = _sg_get_edit_mode(cfg_dir)
        if mode == "off":
            return
        if mode == "warn":
            sys.stderr.write(f"[support-guard] ПРЕДУПРЕЖДЕНИЕ: {reason}. Цель: {rp}\n")
            return
        head = "[support-guard] Редактирование отклонено: это объект типовой конфигурации на поддержке поставщика, прямое редактирование молча сломает будущие обновления."
        cfe = "Рекомендуемый путь: внести доработку в расширение (навыки cfe-borrow / cfe-patch-method) — состояние поддержки менять не нужно, обновления вендора сохраняются."
        off_note = "Снять проверку для этой базы: editingAllowedCheck = warn|off в .v8-project.json."
        if code == "capability-off":
            state = f"Состояние: у всей конфигурации выключена возможность изменения (режим read-only «из коробки») — поэтому объект «{rp}» редактировать нельзя."
            fix = (
                "Либо снять защиту явно (навык support-edit, два шага):\n"
                f'  1. support-edit -Path "{cfg_dir}" -Capability on — включить возможность изменения (объекты пока остаются на замке);\n'
                f'  2. support-edit -Path "{rp}" -Set editable — открыть этот объект для редактирования.\n'
                "  Изменение применяется в базу полной загрузкой выгрузки и обходит механизм обновлений вендора."
            )
        elif code == "not-removed":
            state = f"Состояние: объект «{rp}» на поддержке (не снят с поддержки) — его удаление разорвёт обновления вендора."
            fix = (
                "Либо сначала снять объект с поддержки, затем удалять:\n"
                f'  support-edit -Path "{rp}" -Set off-support — объект уходит из-под обновлений, после этого удаление безопасно.'
            )
        else:
            state = f"Состояние: объект «{rp}» на замке (возможность изменения конфигурации включена, но сам объект не редактируется)."
            fix = (
                "Либо разрешить редактирование этого объекта (навык support-edit, выбрать одно):\n"
                f'  support-edit -Path "{rp}" -Set editable — редактировать и дальше получать обновления вендора (возможны конфликты слияния);\n'
                f'  support-edit -Path "{rp}" -Set off-support — снять с поддержки: обновления по объекту больше не приходят.'
            )
        sys.stderr.write(head + "\n" + state + "\n" + cfe + "\n" + fix + "\n" + off_note + "\n")
        sys.exit(1)
    except SystemExit:
        raise
    except Exception:
        return


# ============================================================
# Namespaces
# ============================================================

MD_NS = "http://v8.1c.ru/8.3/MDClasses"
XR_NS = "http://v8.1c.ru/8.3/xcf/readable"
V8_NS = "http://v8.1c.ru/8.1/data/core"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
XS_NS = "http://www.w3.org/2001/XMLSchema"
CFG_NS = "http://v8.1c.ru/8.1/data/enterprise/current-config"
# Версия формата правимого файла — из его же корня. Нужна эмиттерам: часть свойств
# появилась в поздних версиях (напр. <Color> у значения перечисления — в 2.21).
is_format_221 = False
# Версия формата файла объекта: ею же помечается файл таблицы внешнего источника.
format_version = "2.17"
# Префикс current-config, объявленный в КОРНЕ правимого файла (у платформы — cfg).
# None = корень его не объявляет → эмиттер ссылочных типов остаётся на локальной форме.
cfg_prefix = None

NSMAP_WRAPPER = {
    None: MD_NS,
    "xsi": XSI_NS,
    "v8": V8_NS,
    "xr": XR_NS,
    "cfg": CFG_NS,
    "xs": XS_NS,
}

# ============================================================
# Global state
# ============================================================

xml_tree = None   # etree._ElementTree
xml_root = None   # root <MetaDataObject>
obj_element = None  # the object type element (e.g. <Catalog>)
obj_type = ""
md_ns = ""
properties_el = None
child_objects_el = None
obj_name = ""
resolved_path = ""

add_count = 0
remove_count = 0
modify_count = 0
warn_count = 0

# ============================================================
# Utilities
# ============================================================


def info(msg):
    print(f"[INFO] {msg}")


def warn(msg):
    global warn_count
    print(f"[WARN] {msg}")
    warn_count += 1


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


# Побочные файлы (таблица внешнего источника, модуль команды, предопределённые) пишутся после
# основного XML: отказ посреди определения не оставляет на диске ни одного изменения.
pending_writes = {}


def exists_pending_or_file(path):
    return path in pending_writes or os.path.exists(path)


def localname(el):
    return etree.QName(el.tag).localname


def esc_xml(s):
    # Эскейп ЗНАЧЕНИЯ АТРИБУТА: & < > и кавычка — внутри "..." литеральная " невалидна.
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


# ============================================================
# Enum value normalization (same as meta-compile)
# ============================================================

enum_value_aliases = {
    # RegisterType (AccumulationRegister)
    'Balances': 'Balance', 'Остатки': 'Balance', 'Обороты': 'Turnovers',
    # WriteMode (InformationRegister)
    'RecordSubordinate': 'RecorderSubordinate', 'Subordinate': 'RecorderSubordinate',
    'ПодчинениеРегистратору': 'RecorderSubordinate', 'Независимый': 'Independent',
    # DependenceOnCalculationTypes (ChartOfCalculationTypes)
    'NotDependOnCalculationTypes': 'DontUse', 'NoDependence': 'DontUse', 'NotUsed': 'DontUse',
    'Depend': 'OnActionPeriod', 'ПоПериодуДействия': 'OnActionPeriod',
    # InformationRegisterPeriodicity
    'None': 'Nonperiodical', 'Daily': 'Day', 'Monthly': 'Month',
    'Quarterly': 'Quarter', 'Yearly': 'Year',
    'Непериодический': 'Nonperiodical', 'Секунда': 'Second', 'День': 'Day',
    'Месяц': 'Month', 'Квартал': 'Quarter', 'Год': 'Year',
    'ПозицияРегистратора': 'RecorderPosition',
    # DataLockControlMode
    'Автоматический': 'Automatic', 'Управляемый': 'Managed',
    # FullTextSearch
    'Использовать': 'Use', 'НеИспользовать': 'DontUse',
    # Posting
    'Разрешить': 'Allow', 'Запретить': 'Deny',
    # EditType
    'ВДиалоге': 'InDialog', 'ВСписке': 'InList', 'ОбаСпособа': 'BothWays',
    # DefaultPresentation
    'ВВидеНаименования': 'AsDescription', 'ВВидеКода': 'AsCode',
    # FillChecking
    'НеПроверять': 'DontCheck', 'Ошибка': 'ShowError',
    # Indexing
    'НеИндексировать': 'DontIndex', 'Индексировать': 'Index',
    'ИндексироватьСДопУпорядочиванием': 'IndexWithAdditionalOrder',
}

# Словарь ищет ПОЛЬЗОВАТЕЛЬСКИЙ ввод — поиск регистронезависим, как хеш-таблица PS1.
enum_value_aliases = CIDict(enum_value_aliases)

valid_enum_values = {
    'RegisterType': ['Balance', 'Turnovers'],
    'WriteMode': ['Independent', 'RecorderSubordinate'],
    'InformationRegisterPeriodicity': ['Nonperiodical', 'Second', 'Day', 'Month', 'Quarter', 'Year', 'RecorderPosition'],
    'DependenceOnCalculationTypes': ['DontUse', 'OnActionPeriod', 'OnRegistrationPeriod'],
    # AutomaticAndManaged — только у внешнего источника данных и его таблиц.
    'DataLockControlMode': ['Automatic', 'Managed', 'AutomaticAndManaged'],
    'FullTextSearch': ['Use', 'DontUse'],
    'DataHistory': ['Use', 'DontUse'],
    'DefaultPresentation': ['AsDescription', 'AsCode'],
    # Уточнение по виду объекта («Вид.Свойство») — проверяется раньше общего списка. AsNumber
    # («в виде номера») есть только у задачи: у справочника и прочих платформа его отвергает
    # («Неверное значение перечисления», 8.3.24 и 8.5.1).
    'Task.DefaultPresentation': ['AsDescription', 'AsNumber'],
    'Posting': ['Allow', 'Deny'],
    'RealTimePosting': ['Allow', 'Deny'],
    'EditType': ['InDialog', 'InList', 'BothWays'],
    'HierarchyType': ['HierarchyFoldersAndItems', 'HierarchyOfItems'],
    'CodeType': ['String', 'Number'],
    'CodeAllowedLength': ['Variable', 'Fixed'],
    'NumberType': ['String', 'Number'],
    'NumberAllowedLength': ['Variable', 'Fixed'],
    'RegisterRecordsDeletion': ['AutoDelete', 'AutoDeleteOnUnpost', 'AutoDeleteOff'],
    'RegisterRecordsWritingOnPost': ['WriteModified', 'WriteSelected'],
    'ReturnValuesReuse': ['DontUse', 'DuringRequest', 'DuringSession'],
    'ReuseSessions': ['DontUse', 'Use', 'AutoUse'],
    'FillChecking': ['DontCheck', 'ShowError'],
    'Indexing': ['DontIndex', 'Index', 'IndexWithAdditionalOrder'],
    # Значения — по XSD платформы; не встреченные в выгрузках БП/УНФ/ERP подтверждены загрузкой и
    # выгрузкой на 8.3.24 и 8.5.1. Имя с разным смыслом у разных владельцев — только ключом «Контекст.Свойство».
    'ChoiceFoldersAndItems': ['Items', 'Folders', 'FoldersAndItems'],
    'NumberPeriodicity': ['Nonperiodical', 'Year', 'Quarter', 'Month', 'Day'],
    'ParameterUseMode': ['Single', 'Multiple'],
    'Representation': ['Auto', 'Text', 'Picture', 'PictureAndText'],
    'OnMainServerUnavalableBehavior': ['Auto', 'MakeDisable', 'DontChangeBehavior'],
    'FormType': ['Managed', 'Ordinary'],
    'MoveBoundaryOnPosting': ['DontMove', 'Move'],
    'SequenceFilling': ['AutoFill', 'AutoFillOff'],
    'TaskNumberAutoPrefix': ['BusinessProcessNumber', 'DontUse'],
    'AutoUse': ['DontUse', 'Use'],
    'DataSeparation': ['DontUse', 'Separate'],
    'UsersSeparation': ['DontUse', 'Separate'],
    'AuthenticationSeparation': ['DontUse', 'Separate'],
    'ConfigurationExtensionsSeparation': ['DontUse', 'Separate'],
    'SeparatedDataUse': ['Independently', 'IndependentlyAndSimultaneously'],
    'TemplateType': ['SpreadsheetDocument', 'BinaryData', 'ActiveDocument', 'HTMLDocument', 'TextDocument', 'GeographicalSchema', 'GraphicalSchema', 'DataCompositionSchema', 'DataCompositionAppearanceTemplate', 'AddIn'],
    'UseInInterfaceCompatibilityMode': ['Any', 'Taxi', 'Version85'],
    'TypeReductionMode': ['TransformValues', 'DeleteData', 'Deny'],
    'TransactionsIsolationLevel': ['Auto', 'ReadUncommitted', 'ReadCommitted', 'RepeatableRead', 'Serializable'],
    'TableType': ['Table', 'Expression'],
    'TableDataType': ['NonobjectData', 'ObjectData'],
    'ChoiceDataGetModeOnInputByString': ['Directly', 'Background'],
    'HTTPMethod': ['GET', 'HEAD', 'PUT', 'POST', 'DELETE', 'PATCH', 'MERGE', 'OPTIONS', 'TRACE', 'CONNECT', 'PROPFIND', 'PROPPATCH', 'MOVE', 'COPY', 'LOCK', 'UNLOCK', 'MKCOL', 'Any'],
    'TransferDirection': ['In', 'Out', 'InOut'],
    'ValueChange': ['Clear', 'DontChange'],
    # QuickChoice у справочника и других ссылочных — булево; перечислением он бывает здесь:
    'Constant.QuickChoice': ['Auto', 'Use', 'DontUse'],
    'CommonAttribute.QuickChoice': ['Auto', 'Use', 'DontUse'],
    'Attribute.QuickChoice': ['Auto', 'Use', 'DontUse'],
    # Use: у реквизита и ТЧ — для групп/элементов; у состава общего реквизита — Auto/Use/DontUse;
    # у регламентного задания — булево, у параметра функциональных опций — список (общего ключа нет).
    'Attribute.Use': ['ForItem', 'ForFolder', 'ForFolderAndItem'],
    'TabularSection.Use': ['ForItem', 'ForFolder', 'ForFolderAndItem'],
    'CommonAttributeContent.Use': ['Auto', 'Use', 'DontUse'],
    # Свойства объекта, которые модель меняет через modify-property и свойства реквизита — как в meta-compile
    'Category': ['NavigationPanel', 'ActionsPanel', 'FormCommandBar', 'FormNavigationPanel'],
    'ChoiceHistoryOnInput': ['Auto', 'DontUse'],
    'ChoiceMode': ['BothWays', 'QuickChoice', 'FromForm'],
    'CodeSeries': ['WholeCatalog', 'WithinSubordination', 'WithinOwnerSubordination', 'WholeCharacteristicKind', 'WholeChartOfAccounts'],
    'CreateOnInput': ['Auto', 'Use', 'DontUse'],
    'FullTextSearchOnInputByString': ['Use', 'DontUse'],
    'PredefinedDataUpdate': ['Auto', 'DontAutoUpdate', 'AutoUpdate'],
    'SearchStringModeOnInputByString': ['Begin', 'AnyPart'],
    'SubordinationUse': ['ToItems', 'ToFolders', 'ToFoldersAndItems'],
}


def normalize_enum_value(prop_name, value):
    valid = valid_enum_values.get(f"{obj_type}.{prop_name}") or valid_enum_values.get(prop_name)
    # 1. Check alias dictionary — silent auto-correct. Словарь общий для всех свойств: у свойства со
    # списком алиас берётся, только если его результат в списке (иначе «None» дало бы Nonperiodical везде)
    alias_key = next((k for k in enum_value_aliases if k.lower() == value.lower()), None)
    if alias_key is not None:
        aliased = enum_value_aliases[alias_key]
        if not valid or aliased in valid:
            return aliased
    # 2. Case-insensitive match against valid values — silent. Список вида объекта — раньше общего.
    if valid:
        for v in valid:
            if v.lower() == value.lower():
                return v
        # 3. Known property, unknown value — error with hint
        print(f"Invalid value '{value}' for property '{prop_name}'. Valid values: {', '.join(valid)}", file=sys.stderr)
        sys.exit(1)
    # 4. Unknown property — pass-through (no validation data)
    return value


def get_enum_field(obj, field, prop_name):
    """Значение перечисления из поля объекта DSL (реквизит, таблица внешнего источника…). Не задано —
    только null или пустая строка: false — значение, его проверит список, а не молча заменит умолчание."""
    if obj is None:
        return ''
    v = obj.get(field)
    if v is None or str(v) == '':
        return ''
    return normalize_enum_value(prop_name, str(v))


def quick_choice_from_bool(v):
    """QuickChoice-перечисление (реквизит, константа, общий реквизит) из булева: true → Use, false → DontUse;
    строки "true"/"false" — так же (строчная форма). Иначе None — значение идёт обычной нормализацией."""
    if isinstance(v, bool):
        return 'Use' if v else 'DontUse'
    if str(v).lower() == 'true':
        return 'Use'
    if str(v).lower() == 'false':
        return 'DontUse'
    return None


def get_child_prop_value(xml_tag, change_prop, change_value):
    """Значение свойства реквизита/измерения/ресурса/ТЧ. QuickChoice здесь — перечисление (Auto/Use/
    DontUse): булево — Use/DontUse, как в meta-compile (литерал true/false платформа не примет). Список —
    контекстный («Attribute.QuickChoice», «TabularSection.Use»), если он есть, иначе общий по свойству."""
    if change_prop == 'QuickChoice':
        qcb = quick_choice_from_bool(change_value)
        if qcb:
            return qcb
    if isinstance(change_value, bool):
        return "true" if change_value else "false"
    ctx = 'TabularSection' if xml_tag == 'TabularSection' else 'Attribute'
    enum_key = f"{ctx}.{change_prop}" if f"{ctx}.{change_prop}" in valid_enum_values else change_prop
    return normalize_enum_value(enum_key, str(change_value))


def new_uuid():
    return str(uuid.uuid4())


def split_camel_case(name):
    if not name:
        return name
    # Insert space between lowercase Cyrillic and uppercase Cyrillic
    result = re.sub(r"([а-яё])([А-ЯЁ])", r"\1 \2", name)
    # Insert space between lowercase Latin and uppercase Latin
    result = re.sub(r"([a-z])([A-Z])", r"\1 \2", result)
    if len(result) > 1:
        result = result[0] + result[1:].lower()
    return result


# ============================================================
# Synonym tables
# ============================================================

operation_synonyms = {
    "add": "add", "добавить": "add",
    "remove": "remove", "удалить": "remove",
    "modify": "modify", "изменить": "modify",
}

child_type_synonyms = {
    "attributes": "attributes", "реквизиты": "attributes", "attrs": "attributes",
    "tabularsections": "tabularSections", "табличныечасти": "tabularSections", "тч": "tabularSections", "ts": "tabularSections",
    "dimensions": "dimensions", "измерения": "dimensions", "dims": "dimensions",
    "resources": "resources", "ресурсы": "resources", "res": "resources",
    "enumvalues": "enumValues", "значения": "enumValues", "values": "enumValues",
    "columns": "columns", "графы": "columns", "колонки": "columns",
    "forms": "forms", "формы": "forms",
    "templates": "templates", "макеты": "templates",
    "commands": "commands", "команды": "commands",
    "properties": "properties", "свойства": "properties",
    "fields": "fields", "поля": "fields",
    "tables": "tables", "таблицы": "tables",
    "functions": "functions", "функции": "functions",
}

type_synonyms = {
    "число": "Number",
    "строка": "String",
    "булево": "Boolean",
    "дата": "Date",
    "датавремя": "DateTime",
    "хранилищезначения": "ValueStorage",
    "number": "Number",
    "string": "String",
    "boolean": "Boolean",
    "date": "Date",
    "datetime": "DateTime",
    "valuestorage": "ValueStorage",
    "bool": "Boolean",
    # Reference synonyms
    "справочникссылка": "CatalogRef",
    "документссылка": "DocumentRef",
    "перечислениессылка": "EnumRef",
    "плансчетовссылка": "ChartOfAccountsRef",
    "планвидовхарактеристикссылка": "ChartOfCharacteristicTypesRef",
    "планвидоврасчётассылка": "ChartOfCalculationTypesRef",
    "планвидоврасчетассылка": "ChartOfCalculationTypesRef",
    "планобменассылка": "ExchangePlanRef",
    "бизнеспроцессссылка": "BusinessProcessRef",
    "задачассылка": "TaskRef",
    "определяемыйтип": "DefinedType",
    "definedtype": "DefinedType",
    # Русские имена объектных типов, менеджеров и наборов записей — те самые метки, которые
    # печатает meta-info. Без них раундтрип «прочитал вывод → подал на вход» рвался:
    # `ДокументОбъект.Заказ` из источников подписки компилятор отвергал с «Неизвестный тип»,
    # хотя сам же печатал эту форму через meta-info. Аббревиатуры (ПВХ/ПВР, РС/РН/РБ/РР) приняты
    # наравне с полными именами: вывод навыка сокращает долгие виды, чтобы в списке на сорок
    # реквизитов не терялось имя объекта.
    # Состав держит гард tests/skills/check-typeset-coverage.mjs.
    "бизнеспроцессменеджер": "BusinessProcessManager",
    "бизнеспроцессобъект": "BusinessProcessObject",
    "документменеджер": "DocumentManager",
    "документобъект": "DocumentObject",
    "журналдокументовменеджер": "DocumentJournalManager",
    "задачаменеджер": "TaskManager",
    "задачаобъект": "TaskObject",
    "константаменеджерзначения": "ConstantValueManager",
    "любаяссылка": "AnyRef",
    "любаяссылкаиб": "AnyIBRef",
    "наборзаписейперерасчета": "RecalculationRecordSet",
    "наборзаписейпоследовательности": "SequenceRecordSet",
    "наборзаписейрб": "AccountingRegisterRecordSet",
    "наборзаписейрн": "AccumulationRegisterRecordSet",
    "наборзаписейрр": "CalculationRegisterRecordSet",
    "наборзаписейрс": "InformationRegisterRecordSet",
    "обработкаменеджер": "DataProcessorManager",
    "отчетменеджер": "ReportManager",
    "пврменеджер": "ChartOfCalculationTypesManager",
    "пвробъект": "ChartOfCalculationTypesObject",
    "пврссылка": "ChartOfCalculationTypesRef",
    "пвхменеджер": "ChartOfCharacteristicTypesManager",
    "пвхобъект": "ChartOfCharacteristicTypesObject",
    "пвхссылка": "ChartOfCharacteristicTypesRef",
    "перечислениеменеджер": "EnumManager",
    "планобменаменеджер": "ExchangePlanManager",
    "планобменаобъект": "ExchangePlanObject",
    "плансчетовменеджер": "ChartOfAccountsManager",
    "плансчетовобъект": "ChartOfAccountsObject",
    "регистрбухгалтериименеджер": "AccountingRegisterManager",
    "регистрнакопленияменеджер": "AccumulationRegisterManager",
    "регистррасчетаменеджер": "CalculationRegisterManager",
    "регистрсведенийменеджер": "InformationRegisterManager",
    "справочникменеджер": "CatalogManager",
    "справочникобъект": "CatalogObject",
    "характеристика": "Characteristic",
    "catalogref": "CatalogRef",
    "documentref": "DocumentRef",
    "enumref": "EnumRef",
    # Ниже — записи, которых в этом навыке не было: словарь дополнен до набора meta-compile,
    # который является авторитетом. Расхождение держит tests/skills/check-type-synonyms.mjs.
    "время": "Time",
    "time": "Time",
    "base64binary": "BinaryData",
    "binarydata": "BinaryData",
    "двоичныеданные": "BinaryData",
    "хранилищезначений": "ValueStorage",
    "uuid": "UUID",
    "уникальныйидентификатор": "UUID",
    "integer": "Number(10,0)",
    "int": "Number(10,0)",
    "int4": "Number(10,0)",
    "bigint": "Number(19,0)",
    "int8": "Number(19,0)",
    "smallint": "Number(5,0)",
    "int2": "Number(5,0)",
    "varchar": "String",
    "character varying": "String",
    "numeric": "Number",
    "decimal": "Number",
    "timestamp": "DateTime",
    "bytea": "BinaryData",
    "таблицазначений": "ValueTable",
    "деревозначений": "ValueTree",
    "списокзначений": "ValueListType",
    "стандартныйпериод": "StandardPeriod",
    "внешнийисточникданныхтаблицассылка": "ExternalDataSourceTableRef",
}

# Платформенные типы, требующие префикса v8: (коллекции/периоды, частые в реквизитах
# обработок и отчётов, где набор типов шире, чем у хранимых объектов). Копия реестра meta-compile.
V8_PLATFORM_TYPES = {
    "ValueTable", "ValueTree", "ValueList", "ValueListType", "StandardPeriod",
    "StandardBeginningDate", "PointInTime", "TypeDescription", "FixedArray", "FixedMap",
    "FixedStructure",
}

# ============================================================
# Type system
# ============================================================


# Алиас на локальный словарь: тело resolve_type_str ниже — общая реализация,
# одинаковая во всех навыках (реестр в tests/skills/check-inline-drift.mjs).
TYPE_SYNONYMS = type_synonyms


def resolve_type_str(type_str):
    if not type_str:
        return type_str
    # Прощающий ввод: ведущий префикс приходит копипастой из выгрузки. Без срезания он ломает
    # поиск в словаре — русское имя типа остаётся непереведённым, и платформа отвечает
    # «Неизвестное имя типа». cfg: снимаем всегда — он однозначно означает текущую конфигурацию.
    # Сгенерированный dNpM: (в корпусе на этом URI встречаются d4p1, d5p1, d6p1 — имя префикса
    # платформа выдаёт по порядку объявления) снимаем ТОЛЬКО у ссылочных типов, с точкой:
    # сам по себе префикс многозначен — в формах d5p1:Chart, d5p1:TextDocument,
    # d5p1:GeographicalSchema адресуют чужие пространства имён, и там он часть значения.
    if type_str.startswith('cfg:'):
        type_str = type_str[4:]
    elif '.' in type_str and re.match(r'^d\d+p\d+:', type_str):
        type_str = type_str[type_str.index(':') + 1:]
    # Хвосты, которые дописывает вывод meta-info к множествам типов: суффикс обобщённого метатипа
    # и счётчик состава. Копипаста строки оттуда — обычный путь, поэтому хвост снимаем молча.
    # Срезаем ТОЛЬКО эти известные формы: круглые скобки заняты параметризованными типами
    # (Число(15,2)), слепой срез скобок сломал бы их.
    type_str = re.sub(r'\s*\((?:все|all)\)\s*$', '', type_str, flags=re.IGNORECASE).strip()
    type_str = re.sub(r'\s*[—-]\s*(?:типов|types):\s*\d+\s*$', '', type_str, flags=re.IGNORECASE).strip()
    type_str = re.sub(r'\s*\((?:типов|types):\s*\d+\)\s*$', '', type_str, flags=re.IGNORECASE).strip()
    # Параметризованные типы: Number(15,2), Строка(100)
    m = re.match(r'^([^(]+)\((.+)\)$', type_str)
    if m:
        base_name = m.group(1).strip()
        params = m.group(2)
        resolved = TYPE_SYNONYMS.get(base_name.lower())
        if resolved:
            return f'{resolved}({params})'
        return type_str
    # Ссылочные типы: СправочникСсылка.Организации -> CatalogRef.Организации
    if '.' in type_str:
        dot_idx = type_str.index('.')
        prefix = type_str[:dot_idx]
        suffix = type_str[dot_idx:]  # includes the dot
        resolved = TYPE_SYNONYMS.get(prefix.lower())
        if resolved:
            return f'{resolved}{suffix}'
        return type_str
    # Простое имя
    resolved = TYPE_SYNONYMS.get(type_str.lower())
    if resolved:
        return resolved
    return type_str
# Разбор примитивного типа DSL: Number / String / Date / DateTime / Time — с синонимами
# (decimal, numeric, Число, Строка, Дата …), в любом регистре, с пробелами в скобках.
# Тело общее у всех навыков-компиляторов (семья в check-inline-drift); умолчание для голого типа
# зависит от места (хранимый реквизит — 10,0 и 10, СКД — без ограничения) и приходит аргументами.
# Возврат: None — не примитив (ссылки, Boolean, …); {'error'} — база примитива узнана, а
# параметры нет (вызывающий сообщает ошибку своим способом); иначе описание квалификаторов.
def parse_primitive_type(type_str, def_digits, def_fraction, def_length):
    m = re.match(r'^\s*([^\s(]+)\s*(\(.*)?$', type_str or '')
    if not m:
        return None
    rest = m.group(2) or ''
    kind = {
        'number': 'Number', 'decimal': 'Number', 'numeric': 'Number', 'число': 'Number',
        'string': 'String', 'строка': 'String',
        'date': 'Date', 'дата': 'Date', 'datetime': 'DateTime', 'датавремя': 'DateTime',
        'time': 'Time', 'время': 'Time',
    }.get(m.group(1).lower())
    if not kind:
        return None
    bad = {'error': (f"Invalid type '{type_str}'. Expected Number, Number(D), Number(D,F), Number(D,F,nonneg), "
                     "String, String(N), String(N,fixed), Date, DateTime, Time")}
    parts = []
    if rest:
        m2 = re.match(r'^\((.*)\)\s*$', rest)
        if not m2:
            return bad
        parts = [p.strip().lower() for p in m2.group(1).split(',')]
    if kind == 'Number':
        sign = 'Any'
        if parts and (parts[-1] == 'nonneg' or parts[-1] == 'any'):
            if parts[-1] == 'nonneg':
                sign = 'Nonnegative'
            parts = parts[:-1]
        if len(parts) > 2:
            return bad
        for p in parts:
            if not re.match(r'^[0-9]{1,9}$', p):
                return bad
        d = int(parts[0]) if len(parts) >= 1 else def_digits
        f = int(parts[1]) if len(parts) >= 2 else (0 if len(parts) == 1 else def_fraction)
        # Дробная часть у числа без ограничения (0,F) платформа молча обнуляет — это ошибка ввода
        if d > 38 or f > d:
            return bad
        return {'kind': 'Number', 'digits': d, 'fraction': f, 'sign': sign}
    if kind == 'String':
        allowed = 'Variable'
        if len(parts) == 2:
            if parts[1] == 'fixed' or parts[1] == 'fix':
                allowed = 'Fixed'
            elif parts[1] != 'variable':
                return bad
        if len(parts) > 2 or (len(parts) >= 1 and not re.match(r'^[0-9]{1,9}$', parts[0])):
            return bad
        length = int(parts[0]) if len(parts) >= 1 else def_length
        # Фиксированную длину у неограниченной строки платформа молча снимает — это ошибка ввода
        if allowed == 'Fixed' and length == 0:
            return bad
        return {'kind': 'String', 'length': length, 'allowed': allowed}
    if parts:
        return bad
    return {'kind': 'Date', 'fractions': kind}


def build_type_content_xml(indent, type_str):
    if not type_str:
        return ""

    # Composite type: "Type1 + Type2 + Type3"
    if " + " in type_str:
        parts = [p.strip() for p in type_str.split("+")]
        results = []
        for part in parts:
            inner = build_type_content_xml(indent, part)
            if inner:
                results.append(inner)
        return "\r\n".join(results)

    type_str = resolve_type_str(type_str)
    lines = []

    # Boolean
    if type_str == "Boolean":
        lines.append(f"{indent}<v8:Type>xs:boolean</v8:Type>")
        return "\r\n".join(lines)

    # ValueStorage (ХранилищеЗначения) — v8:ValueStorage. xs:base64Binary платформа читает как ДвоичныеДанные.
    if type_str == "ValueStorage":
        lines.append(f"{indent}<v8:Type>v8:ValueStorage</v8:Type>")
        return "\r\n".join(lines)

    # Примитивы: String / Number / Date / DateTime / Time. Голый тип хранимого реквизита — String(10)
    # и Number(10,0), как в meta-compile.
    prim = parse_primitive_type(type_str, 10, 0, 10)
    if prim:
        if prim.get('error'):
            print(prim['error'], file=sys.stderr)
            sys.exit(1)
        if prim['kind'] == 'String':
            lines.append(f"{indent}<v8:Type>xs:string</v8:Type>")
            lines.append(f"{indent}<v8:StringQualifiers>")
            lines.append(f"{indent}\t<v8:Length>{prim['length']}</v8:Length>")
            lines.append(f"{indent}\t<v8:AllowedLength>{prim['allowed']}</v8:AllowedLength>")
            lines.append(f"{indent}</v8:StringQualifiers>")
        elif prim['kind'] == 'Number':
            lines.append(f"{indent}<v8:Type>xs:decimal</v8:Type>")
            lines.append(f"{indent}<v8:NumberQualifiers>")
            lines.append(f"{indent}\t<v8:Digits>{prim['digits']}</v8:Digits>")
            lines.append(f"{indent}\t<v8:FractionDigits>{prim['fraction']}</v8:FractionDigits>")
            lines.append(f"{indent}\t<v8:AllowedSign>{prim['sign']}</v8:AllowedSign>")
            lines.append(f"{indent}</v8:NumberQualifiers>")
        else:
            lines.append(f"{indent}<v8:Type>xs:dateTime</v8:Type>")
            lines.append(f"{indent}<v8:DateQualifiers>")
            lines.append(f"{indent}\t<v8:DateFractions>{prim['fractions']}</v8:DateFractions>")
            lines.append(f"{indent}</v8:DateQualifiers>")
        return "\r\n".join(lines)

    # UUID
    if type_str == "UUID":
        lines.append(f"{indent}<v8:Type>v8:UUID</v8:Type>")
        return "\r\n".join(lines)

    # BinaryData — xs:base64Binary СО своими квалификаторами (в отличие от ХранилищаЗначения).
    # Формы и умолчание — как в meta-compile, который здесь авторитет системы типов.
    if re.match(r"^BinaryData(\(|$)", type_str, re.I):
        m_bin = re.match(r"^BinaryData(?:\((\d+)(?:,\s*(fixed|variable))?\))?$", type_str, re.I)
        if not m_bin:
            print(f"Неверный тип '{type_str}': ждётся BinaryData, BinaryData(Длина) или BinaryData(Длина,fixed|variable).", file=sys.stderr)
            sys.exit(1)
        blen = m_bin.group(1) or "4294967292"
        if m_bin.group(2):
            ballowed = "Fixed" if m_bin.group(2).lower() == "fixed" else "Variable"
        else:
            ballowed = "Variable" if m_bin.group(1) else "Fixed"
        lines.append(f"{indent}<v8:Type>xs:base64Binary</v8:Type>")
        lines.append(f"{indent}<v8:BinaryDataQualifiers>")
        lines.append(f"{indent}\t<v8:Length>{blen}</v8:Length>")
        lines.append(f"{indent}\t<v8:AllowedLength>{ballowed}</v8:AllowedLength>")
        lines.append(f"{indent}</v8:BinaryDataQualifiers>")
        return "\r\n".join(lines)

    # Платформенные типы (коллекции/периоды) — префикс v8:, объявлен в шапке файла.
    if type_str in V8_PLATFORM_TYPES:
        lines.append(f"{indent}<v8:Type>v8:{type_str}</v8:Type>")
        return "\r\n".join(lines)

    # Характеристика ПВХ — множество типов, как и ОпределяемыйТип.
    if re.match(r"^Characteristic\.(.+)$", type_str):
        lines.append(f"{indent}<v8:TypeSet>cfg:{type_str}</v8:TypeSet>")
        return "\r\n".join(lines)

    # Голый метатип-категория без имени объекта — «любой объект категории», это TypeSet.
    if re.match(r"^(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|"
                r"ChartOfCalculationTypesRef|ExchangePlanRef|BusinessProcessRef|TaskRef|AnyRef|AnyIBRef)$", type_str):
        lines.append(f"{indent}<v8:TypeSet>cfg:{type_str}</v8:TypeSet>")
        return "\r\n".join(lines)

    # DefinedType
    m = re.match(r"^DefinedType\.(.+)$", type_str)
    if m:
        dt_name = m.group(1)
        lines.append(f"{indent}<v8:TypeSet>cfg:DefinedType.{dt_name}</v8:TypeSet>")
        return "\r\n".join(lines)

    # Ссылочные типы — префиксом, объявленным в КОРНЕ файла (у платформы это cfg).
    # Раньше здесь всегда объявлялся локальный xmlns:d5p1 на тот же URI, что уже есть
    # в шапке: платформа принимала, но при цикле «загрузить в базу → выгрузить»
    # переписывала каждый ссылочный тип в cfg: — diff-шум на ровном месте.
    # Если корень URI не объявляет (файл не от платформы), остаёмся на самодостаточной
    # локальной форме: префикс тут — ТЕКСТ узла, XML-слой про него не знает и сам
    # объявление не добавит, так что иначе получился бы неразрешимый префикс.
    m = re.match(
        r"^(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|"
        r"ChartOfCalculationTypesRef|ExchangePlanRef|BusinessProcessRef|BusinessProcessRoutePointRef|"
        r"TaskRef|ExternalDataSourceTableRef)\.(.+)$",
        type_str,
    )
    if m:
        if cfg_prefix:
            lines.append(f'{indent}<v8:Type>{cfg_prefix}:{type_str}</v8:Type>')
        else:
            lines.append(f'{indent}<v8:Type xmlns:d5p1="{CFG_NS}">d5p1:{type_str}</v8:Type>')
        return "\r\n".join(lines)

    # Fallback
    lines.append(f"{indent}<v8:Type>{type_str}</v8:Type>")
    return "\r\n".join(lines)


def build_value_type_xml(indent, type_str):
    inner = build_type_content_xml(f"{indent}\t", type_str)
    return f"{indent}<Type>\r\n{inner}\r\n{indent}</Type>"


def build_fill_value_xml(indent, type_str):
    if not type_str:
        return f'{indent}<FillValue xsi:nil="true"/>'
    type_str = resolve_type_str(type_str)
    if type_str == "Boolean":
        return f'{indent}<FillValue xsi:type="xs:boolean">false</FillValue>'
    if type_str.startswith("String"):
        return f'{indent}<FillValue xsi:type="xs:string"/>'
    if type_str.startswith("Number"):
        return f'{indent}<FillValue xsi:type="xs:decimal">0</FillValue>'
    return f'{indent}<FillValue xsi:nil="true"/>'


def build_mltext_xml(indent, tag, text):
    # Строка → один язык (ru); словарь { "ru": ..., "en": ... } → по элементу на язык.
    if isinstance(text, dict):
        pairs = [(str(k), str(v)) for k, v in text.items()]
    elif text is not None and str(text):
        pairs = [("ru", str(text))]
    else:
        pairs = []
    if not pairs:
        return f"{indent}<{tag}/>"
    lines = [f"{indent}<{tag}>"]
    for lang, content in pairs:
        lines += [
            f"{indent}\t<v8:item>",
            f"{indent}\t\t<v8:lang>{lang}</v8:lang>",
            f"{indent}\t\t<v8:content>{esc_xml_text(content)}</v8:content>",
            f"{indent}\t</v8:item>",
        ]
    lines.append(f"{indent}</{tag}>")
    return "\r\n".join(lines)


# ============================================================
# DOM helpers
# ============================================================


def import_fragment(xml_string):
    """Parse an XML fragment in the context of our namespace declarations, return list of elements."""
    wrapper = (
        f'<_W xmlns="{MD_NS}"'
        f' xmlns:xsi="{XSI_NS}"'
        f' xmlns:v8="{V8_NS}"'
        f' xmlns:xr="{XR_NS}"'
        f' xmlns:cfg="{CFG_NS}"'
        f' xmlns:app="http://v8.1c.ru/8.2/managed-application/core"'
        f' xmlns:ent="http://v8.1c.ru/8.1/data/enterprise"'
        f' xmlns:xs="{XS_NS}">'
        f"{xml_string}</_W>"
    )
    parser = etree.XMLParser(remove_blank_text=False)
    frag = etree.fromstring(wrapper.encode("utf-8"), parser)
    nodes = []
    for child in frag:
        nodes.append(child)
    return nodes


def get_child_indent(container):
    """Detect indentation of children inside a container element."""
    # В контейнере с детьми первый пробельный узел — это отступ ПЕРЕД первым ребёнком.
    # В пустом (только что раскрытом) единственный пробельный узел — отступ ЗАКРЫВАЮЩЕГО
    # тега, то есть уровень самого контейнера: ребёнку нужен на табуляцию глубже. Без этой
    # поправки первый ребёнок вставал вровень с <ChildObjects>.
    has_elements = len(container) > 0
    extra = "" if has_elements else "\t"
    # Check container.text (text before first child)
    if container.text and "\n" in container.text:
        after_nl = container.text.rsplit("\n", 1)[-1]
        if after_nl and not after_nl.strip():
            return after_nl + extra
    # Check tail of child elements
    for child in container:
        if child.tail and "\n" in child.tail:
            after_nl = child.tail.rsplit("\n", 1)[-1]
            if after_nl and not after_nl.strip():
                return after_nl + extra
    # Fallback: count depth
    depth = 0
    current = container
    while current is not None:
        parent = current.getparent()
        if parent is None:
            break
        if parent is xml_root:
            break
        depth += 1
        current = parent
    return "\t" * (depth + 1)


def insert_before_element(container, new_node, ref_node, child_indent):
    """Insert new_node into container before ref_node. If ref_node is None, append."""
    if ref_node is not None:
        # Insert before ref_node
        idx = list(container).index(ref_node)
        new_node.tail = "\r\n" + child_indent
        container.insert(idx, new_node)
    else:
        # Append: insert before closing tag
        children = list(container)
        if len(children) > 0:
            last = children[-1]
            # The last element's tail is the whitespace before </Container>
            # We set new_node.tail to what last.tail was (newline + parent indent)
            new_node.tail = last.tail
            last.tail = "\r\n" + child_indent
            container.append(new_node)
        else:
            # Container is empty (possibly self-closing)
            parent_indent = child_indent[:-1] if len(child_indent) > 0 else ""
            container.text = "\r\n" + child_indent
            new_node.tail = "\r\n" + parent_indent
            container.append(new_node)


def remove_node_with_whitespace(node):
    """Remove an element from its parent, cleaning up whitespace."""
    parent = node.getparent()
    prev = node.getprevious()
    if prev is not None:
        # Transfer tail to previous sibling
        if node.tail:
            prev.tail = node.tail
    else:
        # First child: adjust parent.text
        if node.tail:
            parent.text = node.tail
    parent.remove(node)


def find_element_by_name(container, elem_local_name, name_value):
    """Find a child element of given localname whose Properties/Name (or just Name) == name_value."""
    for child in container:
        if localname(child) != elem_local_name:
            continue
        # Look for Properties/Name or just Name child
        props_el = None
        for gc in child:
            if localname(gc) == "Properties":
                props_el = gc
                break
        search_in = props_el if props_el is not None else child
        for gc in search_in:
            if localname(gc) == "Name":
                text = (gc.text or "").strip()
                if text == name_value:
                    return child
    return None


def ensure_child_objects_open():
    """Ensure ChildObjects element exists and is open (not self-closing empty)."""
    global child_objects_el

    if child_objects_el is not None:
        # Check if it's empty (no child elements)
        has_elements = any(True for _ in child_objects_el)
        if not has_elements:
            # It's empty - add whitespace for proper formatting
            indent = get_child_indent(obj_element)
            child_objects_el.text = "\r\n" + indent
        return

    # No ChildObjects at all - create one after Properties
    indent = get_child_indent(obj_element)

    co_el = etree.Element(f"{{{md_ns}}}ChildObjects")
    co_el.text = "\r\n" + indent

    # Find where to insert: after Properties
    ref_node = None
    found_props = False
    for child in obj_element:
        if localname(child) == "Properties":
            found_props = True
            continue
        if found_props:
            ref_node = child
            break

    if ref_node is not None:
        # Insert before ref_node
        idx = list(obj_element).index(ref_node)
        co_el.tail = "\r\n" + indent
        obj_element.insert(idx, co_el)
    else:
        # Append
        children = list(obj_element)
        if len(children) > 0:
            last = children[-1]
            co_el.tail = last.tail
            last.tail = "\r\n" + indent
            obj_element.append(co_el)
        else:
            parent_indent = indent[:-1] if len(indent) > 0 else ""
            obj_element.text = "\r\n" + indent
            co_el.tail = "\r\n" + parent_indent
            obj_element.append(co_el)

    child_objects_el = co_el


def collapse_child_objects_if_empty():
    """Collapse ChildObjects to self-closing if empty."""
    global child_objects_el
    if child_objects_el is None:
        return
    has_elements = any(True for _ in child_objects_el)
    if not has_elements:
        child_objects_el.text = None


# ============================================================
# Fragment builders
# ============================================================


# Флаг nonneg — то же, что хвост ,nonneg у числового типа; к нечисловому типу не применяется.
def add_nonneg_flag(type_str, flags):
    if not type_str or 'nonneg' not in [str(f).lower() for f in (flags or [])]:
        return type_str
    prim = parse_primitive_type(resolve_type_str(type_str), 10, 0, 10)
    if prim and prim.get('kind') == 'Number':
        return f"Number({prim['digits']},{prim['fraction']},nonneg)"
    return type_str


def parse_attribute_shorthand(val):
    """Parse attribute definition from string shorthand or dict object."""
    if isinstance(val, str):
        s = val
        parsed = {
            "name": "", "type": "", "synonym": "", "comment": "",
            "flags": [], "fillChecking": "", "indexing": "",
            "after": "", "before": "",
        }
        # Extract positional markers: >> after Name, << before Name
        m = re.search(r"\s*>>\s*after\s+(\S+)\s*$", s)
        if m:
            parsed["after"] = m.group(1)
            s = re.sub(r"\s*>>\s*after\s+\S+\s*$", "", s).strip()
        else:
            m = re.search(r"\s*<<\s*before\s+(\S+)\s*$", s)
            if m:
                parsed["before"] = m.group(1)
                s = re.sub(r"\s*<<\s*before\s+\S+\s*$", "", s).strip()

        # Split by | for flags
        parts = s.split("|", 1)
        main_part = parts[0].strip()
        if len(parts) > 1:
            flag_str = parts[1].strip()
            parsed["flags"] = [f.strip().lower() for f in flag_str.split(",") if f.strip()]

        # Split by : for name and type
        colon_parts = main_part.split(":", 1)
        parsed["name"] = colon_parts[0].strip()
        if len(colon_parts) > 1:
            parsed["type"] = colon_parts[1].strip()
        parsed["type"] = add_nonneg_flag(parsed["type"], parsed["flags"])

        parsed["synonym"] = split_camel_case(parsed["name"])
        return parsed

    # Object/dict form
    name = str(val.get("name", ""))
    result = {
        "name": name,
        "type": " + ".join(str(t) for t in val["type"]) if isinstance(val.get("type"), list) else str(val.get("type", "")),
        "synonym": str(val.get("synonym", "")) if val.get("synonym") else split_camel_case(name),
        "comment": str(val.get("comment", "")),
        "flags": list(val.get("flags", [])),
        "fillChecking": normalize_enum_value("FillChecking", str(val.get("fillChecking", ""))) if val.get("fillChecking") else "",
        "indexing": normalize_enum_value("Indexing", str(val.get("indexing", ""))) if val.get("indexing") else "",
        "after": str(val.get("after", "")),
        "before": str(val.get("before", "")),
        # Поле таблицы внешнего источника (контекст eds-field).
        "nameInDataSource": str(val.get("nameInDataSource", "")),
        "readOnly": get_dsl_bool(val, ['readOnly'], False),
        "allowNull": get_dsl_bool(val, ['allowNull'], False),
    }
    # Map flags to properties
    result["type"] = add_nonneg_flag(result["type"], result["flags"])
    if "req" in result["flags"] and not result["fillChecking"]:
        result["fillChecking"] = "ShowError"
    if "index" in result["flags"] and not result["indexing"]:
        result["indexing"] = "Index"
    if "indexadditional" in result["flags"] and not result["indexing"]:
        result["indexing"] = "IndexWithAdditionalOrder"
    return result


def parse_enum_value_shorthand(val):
    """Parse enum value definition from string or dict."""
    if isinstance(val, str):
        name = val
        return {
            "name": name,
            "synonym": split_camel_case(name),
            "comment": "",
            "after": "", "before": "",
        }
    name = str(val.get("name", ""))
    return {
        "name": name,
        "synonym": str(val.get("synonym", "")) if val.get("synonym") else split_camel_case(name),
        "comment": str(val.get("comment", "")),
        "after": str(val.get("after", "")),
        "before": str(val.get("before", "")),
    }


def get_attribute_context():
    """Determine attribute context from object type."""
    if obj_type == "Catalog":
        return "catalog"
    if obj_type == "Table":
        return "eds-field"
    if obj_type == "Document":
        return "document"
    if obj_type in ("InformationRegister", "AccumulationRegister", "AccountingRegister", "CalculationRegister"):
        return "register"
    if obj_type in ("DataProcessor", "Report", "ExternalDataProcessor", "ExternalReport"):
        return "processor"
    return "object"


RESERVED_ATTR_NAMES = {
    'Ref', 'DeletionMark', 'Code', 'Description', 'Date', 'Number', 'Posted',
    'Parent', 'Owner', 'IsFolder', 'Predefined', 'PredefinedDataName',
    'Recorder', 'Period', 'LineNumber', 'Active', 'Order', 'Type', 'OffBalance',
    'Started', 'Completed', 'HeadTask', 'Executed', 'RoutePoint', 'BusinessProcess',
    'ThisNode', 'SentNo', 'ReceivedNo', 'CalculationType', 'RegistrationPeriod',
    'ReversingEntry', 'Account', 'ValueType', 'ActionPeriodIsBasic',
}
RESERVED_ATTR_NAMES_RU = {
    'Ссылка', 'ПометкаУдаления', 'Код', 'Наименование',
    'Дата', 'Номер', 'Проведен', 'Родитель', 'Владелец',
    'ЭтоГруппа', 'Предопределенный', 'ИмяПредопределенныхДанных',
    'Регистратор', 'Период', 'НомерСтроки', 'Активность',
    'Порядок', 'Тип', 'Забалансовый',
    'Стартован', 'Завершен', 'ВедущаяЗадача',
    'Выполнена', 'ТочкаМаршрута', 'БизнесПроцесс',
    'ЭтотУзел', 'НомерОтправленного', 'НомерПринятого',
    'ВидРасчета', 'ПериодРегистрации', 'СторноЗапись',
    'Счет', 'ТипЗначения', 'ПериодДействияБазовый',
}


def reserved_command_names():
    """Имена стандартных команд вида — англ. и рус., в нижнем регистре: команда объекта с таким именем
    не загрузится («Имя команды не может совпадать с именем стандартной команды»; регистр не важен, от
    UseStandardCommands не зависит — замер 8.3.24/8.3.27). Вида нет в карте — ограничения нет
    (перечисление, план обмена; критерий отбора и таблица внешнего источника не замерены)."""
    open_list = {"openlist", "открытьсписок"}
    create = {"create", "создать"}
    folder = {"createfolder", "создатьгруппу"}
    by_value = {"openbyvalue", "открытьпозначению"}
    based_on = {"createbasedon", "создатьнаосновании"}
    return {
        "Catalog":                    open_list | create | folder | by_value | based_on,
        "ChartOfCharacteristicTypes": open_list | create | folder | based_on,
        "Task":                       open_list | create | by_value | based_on,
        "Document":                   open_list | create | based_on,
        "BusinessProcess":            open_list | create | based_on,
        "ChartOfAccounts":            open_list | create | based_on,
        "ChartOfCalculationTypes":    open_list | create | based_on,
        "InformationRegister":        open_list | create | by_value,
        "AccumulationRegister":       open_list,
        "AccountingRegister":         open_list,
        "CalculationRegister":        open_list,
        "DocumentJournal":            open_list,
        "DataProcessor":              {"open", "открыть"},
        "Report":                     {"open", "открыть"},
    }

# Стандартные реквизиты по типу объекта (EN + RU). Совпадение имени реквизита с ними платформа
# не позволит — жёсткий отказ. Контексты вне карты → предупреждение по плоскому списку.
RESERVED_BY_CONTEXT = {
    'catalog': {
        'ref', 'ссылка',
        'deletionmark', 'пометкаудаления',
        'predefined', 'предопределенный',
        'predefineddataname', 'имяпредопределенныхданных',
        'code', 'код',
        'description', 'наименование',
        'owner', 'владелец',
        'parent', 'родитель',
        'isfolder', 'этогруппа',
    },
    'document': {
        'ref', 'ссылка',
        'deletionmark', 'пометкаудаления',
        'date', 'дата',
        'number', 'номер',
        'posted', 'проведен',
    },
}


def build_attribute_fragment(parsed, context, indent, elem_tag="Attribute"):
    """Build XML fragment string for an Attribute element."""
    if not context:
        context = get_attribute_context()

    # Check reserved attribute names (типозависимо: catalog/document — отказ; прочее — предупреждение)
    attr_name = parsed['name']
    ctx_reserved = RESERVED_BY_CONTEXT.get(context)
    if ctx_reserved is not None:
        if attr_name.lower() in ctx_reserved:
            print(f"meta-edit: имя реквизита '{attr_name}' зарезервировано стандартным реквизитом объекта '{context}'. Выберите другое имя.", file=sys.stderr)
            sys.exit(1)
    elif context not in ('tabular', 'processor-tabular', 'eds-field') and (attr_name in RESERVED_ATTR_NAMES or attr_name in RESERVED_ATTR_NAMES_RU):
        print(f"WARNING: Attribute '{attr_name}' conflicts with a standard attribute name. This may cause errors when loading into 1C.", file=sys.stderr)

    uid = new_uuid()
    lines = []

    lines.append(f'{indent}<{elem_tag} uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(parsed['name'])}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", parsed["synonym"]))
    lines.append(f"{indent}\t\t<Comment/>")

    # Type
    type_str = parsed["type"]
    if type_str:
        lines.append(build_value_type_xml(f"{indent}\t\t", type_str))
    else:
        lines.append(f"{indent}\t\t<Type>")
        lines.append(f"{indent}\t\t\t<v8:Type>xs:string</v8:Type>")
        lines.append(f"{indent}\t\t</Type>")

    lines.append(f"{indent}\t\t<PasswordMode>false</PasswordMode>")
    lines.append(f"{indent}\t\t<Format/>")
    lines.append(f"{indent}\t\t<EditFormat/>")
    lines.append(f"{indent}\t\t<ToolTip/>")
    lines.append(f"{indent}\t\t<MarkNegatives>false</MarkNegatives>")
    lines.append(f"{indent}\t\t<Mask/>")
    lines.append(f"{indent}\t\t<MultiLine>false</MultiLine>")
    lines.append(f"{indent}\t\t<ExtendedEdit>false</ExtendedEdit>")
    lines.append(f'{indent}\t\t<MinValue xsi:nil="true"/>')
    lines.append(f'{indent}\t\t<MaxValue xsi:nil="true"/>')

    # FillFromFillingValue/FillValue -- not for register, tabular, or processor
    if context not in ("register", "tabular", "processor"):
        lines.append(f"{indent}\t\t<FillFromFillingValue>false</FillFromFillingValue>")
        lines.append(build_fill_value_xml(f"{indent}\t\t", type_str))

    # FillChecking
    fill_checking = "DontCheck"
    if "req" in parsed["flags"]:
        fill_checking = "ShowError"
    if parsed["fillChecking"]:
        fill_checking = parsed["fillChecking"]
    lines.append(f"{indent}\t\t<FillChecking>{fill_checking}</FillChecking>")

    # Поле внешнего источника (eds-field) не имеет ChoiceFoldersAndItems и LinkByType, а ChoiceForm
    # у него стоит ПОСЛЕ ChoiceHistoryOnInput — порядок снят с выгрузки платформы.
    if context != "eds-field":
        lines.append(f"{indent}\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>")
    lines.append(f"{indent}\t\t<ChoiceParameterLinks/>")
    lines.append(f"{indent}\t\t<ChoiceParameters/>")
    lines.append(f"{indent}\t\t<QuickChoice>Auto</QuickChoice>")
    lines.append(f"{indent}\t\t<CreateOnInput>Auto</CreateOnInput>")
    if context != "eds-field":
        lines.append(f"{indent}\t\t<ChoiceForm/>")
        lines.append(f"{indent}\t\t<LinkByType/>")
    lines.append(f"{indent}\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>")

    if context == "eds-field":
        lines.append(f"{indent}\t\t<ChoiceForm/>")
        nids = parsed.get("nameInDataSource") or parsed["name"]
        lines.append(f"{indent}\t\t<NameInDataSource>{esc_xml_text(str(nids))}</NameInDataSource>")
        ro = "true" if (get_dsl_bool(parsed, ['readOnly'], False) or "readonly" in parsed["flags"]) else "false"
        lines.append(f"{indent}\t\t<ReadOnly>{ro}</ReadOnly>")
        an = "true" if (get_dsl_bool(parsed, ['allowNull'], False) or "nullable" in parsed["flags"]) else "false"
        lines.append(f"{indent}\t\t<AllowNull>{an}</AllowNull>")

    # Use -- catalog only
    if context == "catalog":
        lines.append(f"{indent}\t\t<Use>ForItem</Use>")

    # Indexing/FullTextSearch/DataHistory -- not for non-stored objects
    # Поля внешнего источника: индексами чужой таблицы 1С не владеет.
    if context not in ("processor", "processor-tabular", "eds-field"):
        indexing = "DontIndex"
        if "index" in parsed["flags"]:
            indexing = "Index"
        if "indexadditional" in parsed["flags"]:
            indexing = "IndexWithAdditionalOrder"
        if parsed["indexing"]:
            indexing = parsed["indexing"]
        lines.append(f"{indent}\t\t<Indexing>{indexing}</Indexing>")
        lines.append(f"{indent}\t\t<FullTextSearch>Use</FullTextSearch>")
        lines.append(f"{indent}\t\t<DataHistory>Use</DataHistory>")

    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</{elem_tag}>")
    return "\r\n".join(lines)


def build_tabular_section_fragment(ts_def, indent):
    """Build XML fragment string for a TabularSection element."""
    if isinstance(ts_def, str):
        ts_def = {"name": ts_def}
    ts_name = str(ts_def.get("name", ""))
    ts_synonym = str(ts_def.get("synonym", "")) if ts_def.get("synonym") else split_camel_case(ts_name)
    uid = new_uuid()

    type_prefix = f"{obj_type}TabularSection"
    row_prefix = f"{obj_type}TabularSectionRow"

    lines = []
    lines.append(f'{indent}<TabularSection uuid="{uid}">')

    # InternalInfo
    lines.append(f"{indent}\t<InternalInfo>")
    lines.append(f'{indent}\t\t<xr:GeneratedType name="{type_prefix}.{obj_name}.{ts_name}" category="TabularSection">')
    lines.append(f"{indent}\t\t\t<xr:TypeId>{new_uuid()}</xr:TypeId>")
    lines.append(f"{indent}\t\t\t<xr:ValueId>{new_uuid()}</xr:ValueId>")
    lines.append(f"{indent}\t\t</xr:GeneratedType>")
    lines.append(f'{indent}\t\t<xr:GeneratedType name="{row_prefix}.{obj_name}.{ts_name}" category="TabularSectionRow">')
    lines.append(f"{indent}\t\t\t<xr:TypeId>{new_uuid()}</xr:TypeId>")
    lines.append(f"{indent}\t\t\t<xr:ValueId>{new_uuid()}</xr:ValueId>")
    lines.append(f"{indent}\t\t</xr:GeneratedType>")
    lines.append(f"{indent}\t</InternalInfo>")

    # Properties
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(ts_name)}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", ts_synonym))
    lines.append(f"{indent}\t\t<Comment/>")
    lines.append(f"{indent}\t\t<ToolTip/>")
    lines.append(f"{indent}\t\t<FillChecking>DontCheck</FillChecking>")

    # StandardAttributes (LineNumber)
    lines.append(f"{indent}\t\t<StandardAttributes>")
    lines.append(f'{indent}\t\t\t<xr:StandardAttribute name="LineNumber">')
    lines.append(f"{indent}\t\t\t\t<xr:LinkByType/>")
    lines.append(f"{indent}\t\t\t\t<xr:FillChecking>DontCheck</xr:FillChecking>")
    lines.append(f"{indent}\t\t\t\t<xr:MultiLine>false</xr:MultiLine>")
    lines.append(f"{indent}\t\t\t\t<xr:FillFromFillingValue>false</xr:FillFromFillingValue>")
    lines.append(f"{indent}\t\t\t\t<xr:CreateOnInput>Auto</xr:CreateOnInput>")
    lines.append(f'{indent}\t\t\t\t<xr:MaxValue xsi:nil="true"/>')
    lines.append(f"{indent}\t\t\t\t<xr:ToolTip/>")
    lines.append(f"{indent}\t\t\t\t<xr:ExtendedEdit>false</xr:ExtendedEdit>")
    lines.append(f"{indent}\t\t\t\t<xr:Format/>")
    lines.append(f"{indent}\t\t\t\t<xr:ChoiceForm/>")
    lines.append(f"{indent}\t\t\t\t<xr:QuickChoice>Auto</xr:QuickChoice>")
    lines.append(f"{indent}\t\t\t\t<xr:ChoiceHistoryOnInput>Auto</xr:ChoiceHistoryOnInput>")
    lines.append(f"{indent}\t\t\t\t<xr:EditFormat/>")
    lines.append(f"{indent}\t\t\t\t<xr:PasswordMode>false</xr:PasswordMode>")
    lines.append(f"{indent}\t\t\t\t<xr:DataHistory>Use</xr:DataHistory>")
    lines.append(f"{indent}\t\t\t\t<xr:MarkNegatives>false</xr:MarkNegatives>")
    lines.append(f'{indent}\t\t\t\t<xr:MinValue xsi:nil="true"/>')
    lines.append(f"{indent}\t\t\t\t<xr:Synonym/>")
    lines.append(f"{indent}\t\t\t\t<xr:Comment/>")
    lines.append(f"{indent}\t\t\t\t<xr:FullTextSearch>Use</xr:FullTextSearch>")
    lines.append(f"{indent}\t\t\t\t<xr:ChoiceParameterLinks/>")
    lines.append(f'{indent}\t\t\t\t<xr:FillValue xsi:nil="true"/>')
    lines.append(f"{indent}\t\t\t\t<xr:Mask/>")
    lines.append(f"{indent}\t\t\t\t<xr:ChoiceParameters/>")
    lines.append(f"{indent}\t\t\t</xr:StandardAttribute>")
    lines.append(f"{indent}\t\t</StandardAttributes>")

    # Use -- catalog only
    if obj_type == "Catalog":
        lines.append(f"{indent}\t\t<Use>ForItem</Use>")

    lines.append(f"{indent}\t</Properties>")

    # ChildObjects with attrs
    columns = []
    if ts_def.get("attrs"):
        columns = list(ts_def["attrs"])
    elif ts_def.get("attributes"):
        columns = list(ts_def["attributes"])
    elif ts_def.get("реквизиты"):
        columns = list(ts_def["реквизиты"])

    ts_attr_context = "processor-tabular" if obj_type in ("DataProcessor", "Report", "ExternalDataProcessor", "ExternalReport") else "tabular"
    if columns:
        lines.append(f"{indent}\t<ChildObjects>")
        for col in columns:
            col_parsed = parse_attribute_shorthand(col)
            lines.append(build_attribute_fragment(col_parsed, ts_attr_context, f"{indent}\t\t"))
        lines.append(f"{indent}\t</ChildObjects>")
    else:
        lines.append(f"{indent}\t<ChildObjects/>")

    lines.append(f"{indent}</TabularSection>")
    return "\r\n".join(lines)


def build_dimension_fragment(parsed, register_type, indent):
    """Build XML fragment string for a Dimension element."""
    if not register_type:
        register_type = obj_type
    uid = new_uuid()
    lines = []

    lines.append(f'{indent}<Dimension uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(parsed['name'])}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", parsed["synonym"]))
    lines.append(f"{indent}\t\t<Comment/>")

    type_str = parsed["type"]
    if type_str:
        lines.append(build_value_type_xml(f"{indent}\t\t", type_str))
    else:
        lines.append(f"{indent}\t\t<Type>")
        lines.append(f"{indent}\t\t\t<v8:Type>xs:string</v8:Type>")
        lines.append(f"{indent}\t\t</Type>")

    lines.append(f"{indent}\t\t<PasswordMode>false</PasswordMode>")
    lines.append(f"{indent}\t\t<Format/>")
    lines.append(f"{indent}\t\t<EditFormat/>")
    lines.append(f"{indent}\t\t<ToolTip/>")
    lines.append(f"{indent}\t\t<MarkNegatives>false</MarkNegatives>")
    lines.append(f"{indent}\t\t<Mask/>")
    lines.append(f"{indent}\t\t<MultiLine>false</MultiLine>")
    lines.append(f"{indent}\t\t<ExtendedEdit>false</ExtendedEdit>")
    lines.append(f'{indent}\t\t<MinValue xsi:nil="true"/>')
    lines.append(f'{indent}\t\t<MaxValue xsi:nil="true"/>')

    # InformationRegister: FillFromFillingValue, FillValue
    if register_type == "InformationRegister":
        fill_from = "true" if "master" in parsed["flags"] else "false"
        lines.append(f"{indent}\t\t<FillFromFillingValue>{fill_from}</FillFromFillingValue>")
        lines.append(f'{indent}\t\t<FillValue xsi:nil="true"/>')

    fill_checking = "DontCheck"
    if "req" in parsed["flags"]:
        fill_checking = "ShowError"
    lines.append(f"{indent}\t\t<FillChecking>{fill_checking}</FillChecking>")

    lines.append(f"{indent}\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>")
    lines.append(f"{indent}\t\t<ChoiceParameterLinks/>")
    lines.append(f"{indent}\t\t<ChoiceParameters/>")
    lines.append(f"{indent}\t\t<QuickChoice>Auto</QuickChoice>")
    lines.append(f"{indent}\t\t<CreateOnInput>Auto</CreateOnInput>")
    lines.append(f"{indent}\t\t<ChoiceForm/>")
    lines.append(f"{indent}\t\t<LinkByType/>")
    lines.append(f"{indent}\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>")

    # InformationRegister: Master, MainFilter, DenyIncompleteValues
    if register_type == "InformationRegister":
        master = "true" if "master" in parsed["flags"] else "false"
        main_filter = "true" if "mainfilter" in parsed["flags"] else "false"
        deny_incomplete = "true" if "denyincomplete" in parsed["flags"] else "false"
        lines.append(f"{indent}\t\t<Master>{master}</Master>")
        lines.append(f"{indent}\t\t<MainFilter>{main_filter}</MainFilter>")
        lines.append(f"{indent}\t\t<DenyIncompleteValues>{deny_incomplete}</DenyIncompleteValues>")

    # AccumulationRegister: DenyIncompleteValues
    if register_type == "AccumulationRegister":
        deny_incomplete = "true" if "denyincomplete" in parsed["flags"] else "false"
        lines.append(f"{indent}\t\t<DenyIncompleteValues>{deny_incomplete}</DenyIncompleteValues>")

    indexing = "DontIndex"
    if "index" in parsed["flags"]:
        indexing = "Index"
    lines.append(f"{indent}\t\t<Indexing>{indexing}</Indexing>")

    lines.append(f"{indent}\t\t<FullTextSearch>Use</FullTextSearch>")

    # AccumulationRegister: UseInTotals
    if register_type == "AccumulationRegister":
        use_in_totals = "false" if "nouseintotals" in parsed["flags"] else "true"
        lines.append(f"{indent}\t\t<UseInTotals>{use_in_totals}</UseInTotals>")

    # InformationRegister: DataHistory
    if register_type == "InformationRegister":
        lines.append(f"{indent}\t\t<DataHistory>Use</DataHistory>")

    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</Dimension>")
    return "\r\n".join(lines)


def build_resource_fragment(parsed, register_type, indent):
    """Build XML fragment string for a Resource element."""
    if not register_type:
        register_type = obj_type
    uid = new_uuid()
    lines = []

    lines.append(f'{indent}<Resource uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(parsed['name'])}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", parsed["synonym"]))
    lines.append(f"{indent}\t\t<Comment/>")

    type_str = parsed["type"]
    if type_str:
        lines.append(build_value_type_xml(f"{indent}\t\t", type_str))
    else:
        # Default: Number(15,2)
        lines.append(f"{indent}\t\t<Type>")
        lines.append(f"{indent}\t\t\t<v8:Type>xs:decimal</v8:Type>")
        lines.append(f"{indent}\t\t\t<v8:NumberQualifiers>")
        lines.append(f"{indent}\t\t\t\t<v8:Digits>15</v8:Digits>")
        lines.append(f"{indent}\t\t\t\t<v8:FractionDigits>2</v8:FractionDigits>")
        lines.append(f"{indent}\t\t\t\t<v8:AllowedSign>Any</v8:AllowedSign>")
        lines.append(f"{indent}\t\t\t</v8:NumberQualifiers>")
        lines.append(f"{indent}\t\t</Type>")

    lines.append(f"{indent}\t\t<PasswordMode>false</PasswordMode>")
    lines.append(f"{indent}\t\t<Format/>")
    lines.append(f"{indent}\t\t<EditFormat/>")
    lines.append(f"{indent}\t\t<ToolTip/>")
    lines.append(f"{indent}\t\t<MarkNegatives>false</MarkNegatives>")
    lines.append(f"{indent}\t\t<Mask/>")
    lines.append(f"{indent}\t\t<MultiLine>false</MultiLine>")
    lines.append(f"{indent}\t\t<ExtendedEdit>false</ExtendedEdit>")
    lines.append(f'{indent}\t\t<MinValue xsi:nil="true"/>')
    lines.append(f'{indent}\t\t<MaxValue xsi:nil="true"/>')

    # InformationRegister: FillFromFillingValue, FillValue
    if register_type == "InformationRegister":
        lines.append(f"{indent}\t\t<FillFromFillingValue>false</FillFromFillingValue>")
        lines.append(f'{indent}\t\t<FillValue xsi:nil="true"/>')

    fill_checking = "DontCheck"
    if "req" in parsed["flags"]:
        fill_checking = "ShowError"
    lines.append(f"{indent}\t\t<FillChecking>{fill_checking}</FillChecking>")

    lines.append(f"{indent}\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>")
    lines.append(f"{indent}\t\t<ChoiceParameterLinks/>")
    lines.append(f"{indent}\t\t<ChoiceParameters/>")
    lines.append(f"{indent}\t\t<QuickChoice>Auto</QuickChoice>")
    lines.append(f"{indent}\t\t<CreateOnInput>Auto</CreateOnInput>")
    lines.append(f"{indent}\t\t<ChoiceForm/>")
    lines.append(f"{indent}\t\t<LinkByType/>")
    lines.append(f"{indent}\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>")

    # InformationRegister: Indexing, FullTextSearch, DataHistory
    if register_type == "InformationRegister":
        lines.append(f"{indent}\t\t<Indexing>DontIndex</Indexing>")
        lines.append(f"{indent}\t\t<FullTextSearch>Use</FullTextSearch>")
        lines.append(f"{indent}\t\t<DataHistory>Use</DataHistory>")

    # AccumulationRegister: FullTextSearch
    if register_type == "AccumulationRegister":
        lines.append(f"{indent}\t\t<FullTextSearch>Use</FullTextSearch>")

    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</Resource>")
    return "\r\n".join(lines)


def build_enum_value_fragment(parsed, indent):
    """Build XML fragment string for an EnumValue element."""
    uid = new_uuid()
    lines = []
    lines.append(f'{indent}<EnumValue uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(parsed['name'])}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", parsed["synonym"]))
    lines.append(f"{indent}\t\t<Comment/>")
    # Цвет значения — свойство формата 2.21 (8.5). Без него добавленное значение
    # отличалось бы от соседних, написанных платформой.
    if is_format_221:
        lines.append(f"{indent}\t\t<Color>auto</Color>")
    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</EnumValue>")
    return "\r\n".join(lines)


def build_column_fragment(col_def, indent):
    """Build XML fragment string for a Column element."""
    uid = new_uuid()
    name = ""
    synonym = ""
    indexing = "DontIndex"
    references = []

    if isinstance(col_def, str):
        name = col_def
        synonym = split_camel_case(name)
    else:
        name = str(col_def.get("name", ""))
        synonym = str(col_def.get("synonym", "")) if col_def.get("synonym") else split_camel_case(name)
        if col_def.get("indexing"):
            indexing = normalize_enum_value("Indexing", str(col_def["indexing"]))
        if col_def.get("references"):
            references = list(col_def["references"])

    lines = []
    lines.append(f'{indent}<Column uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(name)}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", synonym))
    lines.append(f"{indent}\t\t<Comment/>")
    lines.append(f"{indent}\t\t<Indexing>{indexing}</Indexing>")
    if references:
        lines.append(f"{indent}\t\t<References>")
        for ref in references:
            lines.append(f'{indent}\t\t\t<xr:Item xsi:type="xr:MDObjectRef">{esc_xml_text(normalize_md_object_ref(str(ref)))}</xr:Item>')
        lines.append(f"{indent}\t\t</References>")
    else:
        lines.append(f"{indent}\t\t<References/>")
    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</Column>")
    return "\r\n".join(lines)


def build_command_fragment(name, indent):
    """Build XML fragment for a Command (it has no separate file -- all inline).

    Property order is the platform's -- do not reorder.
    """
    uid = new_uuid()
    synonym = split_camel_case(name)
    lines = []
    lines.append(f'{indent}<Command uuid="{uid}">')
    lines.append(f"{indent}\t<Properties>")
    lines.append(f"{indent}\t\t<Name>{esc_xml_text(name)}</Name>")
    lines.append(build_mltext_xml(f"{indent}\t\t", "Synonym", synonym))
    lines.append(f"{indent}\t\t<Comment/>")
    lines.append(f"{indent}\t\t<Group>FormNavigationPanelGoTo</Group>")
    lines.append(f"{indent}\t\t<CommandParameterType/>")
    lines.append(f"{indent}\t\t<ParameterUseMode>Single</ParameterUseMode>")
    lines.append(f"{indent}\t\t<ModifiesData>false</ModifiesData>")
    lines.append(f"{indent}\t\t<Representation>Auto</Representation>")
    lines.append(f"{indent}\t\t<ToolTip/>")
    lines.append(f"{indent}\t\t<Picture/>")
    lines.append(f"{indent}\t\t<Shortcut/>")
    lines.append(f"{indent}\t\t<OnMainServerUnavalableBehavior>Auto</OnMainServerUnavalableBehavior>")
    lines.append(f"{indent}\t</Properties>")
    lines.append(f"{indent}</Command>")
    return "\r\n".join(lines)

# ============================================================
# Name uniqueness check
# ============================================================


def get_all_child_names():
    """Get dict of all child element names -> element localname."""
    names = {}
    if child_objects_el is None:
        return names
    for child in child_objects_el:
        props_el = None
        for gc in child:
            if localname(gc) == "Properties":
                props_el = gc
                break
        # Часть детей регистрируется голым текстом, без <Properties>: <Table>Имя</Table>,
        # <Form>Имя</Form>, <Template>Имя</Template>. Пропуская их, проверка «уже существует»
        # становилась мёртвой — повторное добавление давало второй такой же узел.
        if props_el is None:
            n = (child.text or "").strip()
            if n:
                names[n] = localname(child)
            continue
        for gc in props_el:
            if localname(gc) == "Name":
                n = (gc.text or "").strip()
                if n:
                    names[n] = localname(child)
                break
    return names


# ============================================================
# Context and allowed child types
# ============================================================

valid_child_types = {
    "Catalog": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "Document": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "ExchangePlan": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "ChartOfAccounts": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "ChartOfCharacteristicTypes": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "ChartOfCalculationTypes": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "BusinessProcess": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "Task": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "Report": ["attributes", "tabularSections", "forms", "templates", "commands"],
    "DataProcessor": ["attributes", "tabularSections", "forms", "templates", "commands"],
    # Внешняя обработка/отчёт: команд объекта нет — платформа выбрасывает их при сборке.
    "ExternalDataProcessor": ["attributes", "tabularSections", "forms", "templates"],
    "ExternalReport": ["attributes", "tabularSections", "forms", "templates"],
    "Enum": ["enumValues", "forms", "templates", "commands"],
    "InformationRegister": ["dimensions", "resources", "attributes", "forms", "templates", "commands"],
    "AccumulationRegister": ["dimensions", "resources", "attributes", "forms", "templates", "commands"],
    "AccountingRegister": ["dimensions", "resources", "attributes", "forms", "templates", "commands"],
    "CalculationRegister": ["dimensions", "resources", "attributes", "forms", "templates", "commands"],
    "DocumentJournal": ["columns", "forms", "templates", "commands"],
    "Constant": ["forms"],
    "ExternalDataSource": ["tables", "functions"],
    "Table": ["fields", "forms", "templates", "commands"],
}

def object_child_order():
    """Порядок групп в <ChildObjects> объекта по виду. Это xs:sequence <Вид>ChildObjects из MDClasses XSD,
    сверенный выгрузкой платформы: выгрузка сама ставит группы в этот порядок, так что вставка не на место
    даёт дифф при следующей выгрузке. Единого порядка нет — у документа Form стоит до TabularSection."""
    return {
        "Catalog":                    ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "Document":                   ["Attribute", "Form", "TabularSection", "Template", "Command"],
        "ExchangePlan":               ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "ChartOfCharacteristicTypes": ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "ChartOfAccounts":            ["Attribute", "TabularSection", "AccountingFlag", "ExtDimensionAccountingFlag", "Form", "Template", "Command"],
        "ChartOfCalculationTypes":    ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "BusinessProcess":            ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "Task":                       ["Attribute", "TabularSection", "Form", "Template", "AddressingAttribute", "Command"],
        "DataProcessor":              ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "Report":                     ["Attribute", "TabularSection", "Form", "Template", "Command"],
        "ExternalDataProcessor":      ["Attribute", "TabularSection", "Form", "Template"],
        "ExternalReport":             ["Attribute", "TabularSection", "Form", "Template"],
        "Enum":                       ["EnumValue", "Form", "Template", "Command"],
        "InformationRegister":        ["Resource", "Attribute", "Dimension", "Form", "Template", "Command"],
        "AccumulationRegister":       ["Resource", "Attribute", "Dimension", "Form", "Template", "Command"],
        "AccountingRegister":         ["Dimension", "Resource", "Attribute", "Form", "Template", "Command"],
        "CalculationRegister":        ["Resource", "Attribute", "Dimension", "Recalculation", "Form", "Template", "Command"],
        "DocumentJournal":            ["Column", "Form", "Template", "Command"],
        "Table":                      ["Field", "Form", "Command", "Template"],
        "ExternalDataSource":         ["Table", "Cube", "Function"],
        "Cube":                       ["DimensionTable", "Dimension", "Resource", "Form", "Command", "Template"],
        "DimensionTable":             ["Field", "Form", "Command", "Template"],
        "FilterCriterion":            ["Form", "Command"],
        "SettingsStorage":            ["Form", "Template"],
        "TabularSection":             ["Attribute"],
    }


def find_child_anchor(container, tag, obj_type):
    """Элемент <ChildObjects>, ПЕРЕД которым встаёт новый <tag>; None — дописать в конец.
    Сразу за последним элементом своего тега, иначе перед первым элементом группы, идущей
    по канону вида позже. Вид или тег вне канона — None, как раньше."""
    children = [c for c in container if isinstance(c.tag, str)]
    last_idx = -1
    for i, c in enumerate(children):
        if c.tag.rsplit('}', 1)[-1] == tag:
            last_idx = i
    if last_idx >= 0:
        return children[last_idx + 1] if last_idx + 1 < len(children) else None
    order = object_child_order().get(obj_type)
    if not order or tag not in order:
        return None
    later = order[order.index(tag) + 1:]
    for c in children:
        if c.tag.rsplit('}', 1)[-1] in later:
            return c
    return None

# Map from DSL child type to XML element name
child_type_to_xml_tag = {
    "attributes": "Attribute",
    "tabularSections": "TabularSection",
    "dimensions": "Dimension",
    "resources": "Resource",
    "enumValues": "EnumValue",
    "columns": "Column",
    "forms": "Form",
    "templates": "Template",
    "commands": "Command",
    "fields": "Field",
    "tables": "Table",
    "functions": "Function",
}

# ============================================================
# Section 8b: Внешние источники данных — копии из meta-compile
# ============================================================
# Тела ниже скопированы из meta-compile и обязаны совпадать с ним байт в байт:
# таблица внешнего источника собирается в ОТДЕЛЬНЫЙ файл, и формат этого файла
# должен быть один и тот же, кем бы он ни был создан. Держит check-inline-drift.mjs.

xmlns_decl = 'xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:app="http://v8.1c.ru/8.2/managed-application/core" xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config" xmlns:cmi="http://v8.1c.ru/8.2/managed-application/cmi" xmlns:ent="http://v8.1c.ru/8.1/data/enterprise" xmlns:lf="http://v8.1c.ru/8.2/managed-application/logform" xmlns:style="http://v8.1c.ru/8.1/data/ui/style" xmlns:sys="http://v8.1c.ru/8.1/data/ui/fonts/system" xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:v8ui="http://v8.1c.ru/8.1/data/ui" xmlns:web="http://v8.1c.ru/8.1/data/ui/colors/web" xmlns:win="http://v8.1c.ru/8.1/data/ui/colors/windows" xmlns:xen="http://v8.1c.ru/8.3/xcf/enums" xmlns:xpr="http://v8.1c.ru/8.3/xcf/predef" xmlns:xr="http://v8.1c.ru/8.3/xcf/readable" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
lines = []


def X(text):
    lines.append(text)

# ML-значение: строка → один <v8:item> ru; dict {lang: content} → item на язык (в порядке ключей).

def emit_ml_items(indent, val):
    if isinstance(val, dict):
        for k, v in val.items():
            X(f'{indent}<v8:item>')
            X(f'{indent}\t<v8:lang>{k}</v8:lang>')
            X(f'{indent}\t<v8:content>{esc_xml_text(str(v))}</v8:content>')
            X(f'{indent}</v8:item>')
    else:
        X(f'{indent}<v8:item>')
        X(f'{indent}\t<v8:lang>ru</v8:lang>')
        X(f'{indent}\t<v8:content>{esc_xml_text(str(val))}</v8:content>')
        X(f'{indent}</v8:item>')

def emit_mltext(indent, tag, text):
    # Пусто (None / '') → самозакрывающийся тег.
    if text is None or (isinstance(text, str) and text == ''):
        X(f'{indent}<{tag}/>')
        return
    X(f'{indent}<{tag}>')
    emit_ml_items(f'{indent}\t', text)
    X(f'{indent}</{tag}>')


def emit_md_ref_list(indent, tag, items):
    """Список MDObjectRef (Documents/RegisterRecords/DocumentMap/…) с <xr:Item>. omit-on-empty."""
    arr = list(items) if items else []
    if arr:
        X(f'{indent}<{tag}>')
        for it in arr:
            X(f'{indent}\t<xr:Item xsi:type="xr:MDObjectRef">{esc_xml_text(normalize_md_object_ref(str(it)))}</xr:Item>')
        X(f'{indent}</{tag}>')
    else:
        X(f'{indent}<{tag}/>')

def get_eds_tables(val):
    """Таблицы: dict имя → массив полей ЛИБО объект со свойствами и ключом fields/columns."""
    tables = {}
    if not val:
        return tables

    def entry(v):
        if isinstance(v, list):
            return {'props': None, 'fields': list(v)}
        f = v.get('fields') if v.get('fields') is not None else v.get('columns')
        return {'props': v, 'fields': list(f) if f else []}

    if isinstance(val, list):
        for t in val:
            tables[str(t.get('name'))] = entry(t)
    else:
        for k, v in val.items():
            tables[k] = entry(v)
    return tables

def get_eds_field_ref(src_name, table_name, field_name):
    """Ссылка на поле таблицы: в DSL короткое имя, в XML — полный путь."""
    if not field_name:
        return ''
    if str(field_name).startswith('ExternalDataSource.'):
        return str(field_name)
    return f'ExternalDataSource.{src_name}.Table.{table_name}.Field.{field_name}'

def emit_eds_field_ref_list(indent, tag, names, src_name, table_name):
    items = [n for n in (names or []) if n]
    if not items:
        X(f'{indent}<{tag}/>')
        return
    X(f'{indent}<{tag}>')
    for n in items:
        X(f'{indent}\t<xr:Field>{esc_xml_text(get_eds_field_ref(src_name, table_name, n))}</xr:Field>')
    X(f'{indent}</{tag}>')

def emit_eds_field_ref_scalar(indent, tag, name, src_name, table_name):
    if not name:
        X(f'{indent}<{tag}/>')
        return
    X(f'{indent}<{tag}>{esc_xml_text(get_eds_field_ref(src_name, table_name, name))}</{tag}>')

def emit_eds_function(indent, fn_name, val, type_xml):
    """Функция внешнего источника. Параметров как объектов метаданных нет: они записаны прямо
    в выражении как &1, &2 (см. reference/external-data-source.md).

    type_xml — уже собранный узел <Type> возвращаемого значения: его рендерит вызывающий навык
    своим эмиттером типов. Так тело функции не зависит от того, какой это навык."""
    fn_synonym = None
    fn_comment = ''
    returns = ''
    return_value = True
    if isinstance(val, str):
        expr = val
    else:
        expr = str(val.get('expression') or val.get('expressionInDataSource') or '')
        returns = str(val.get('returns') or val.get('returnType') or '')
        if val.get('returnValue') is not None:
            return_value = get_dsl_bool(val, ['returnValue'], False)
        fn_synonym = val.get('synonym')
        fn_comment = str(val['comment']) if val.get('comment') else ''
    if not expr:
        print(f"ERROR: Функция '{fn_name}' внешнего источника данных: не задано выражение (ключ expression).",
              file=sys.stderr)
        sys.exit(1)
    X(f'{indent}<Function uuid="{new_uuid()}">')
    X(f'{indent}\t<Properties>')
    X(f'{indent}\t\t<Name>{esc_xml_text(fn_name)}</Name>')
    emit_mltext(f'{indent}\t\t', 'Synonym', fn_synonym)
    if fn_comment:
        X(f'{indent}\t\t<Comment>{esc_xml_text(fn_comment)}</Comment>')
    else:
        X(f'{indent}\t\t<Comment/>')
    X(f'{indent}\t\t<ReturnValue>{"true" if return_value else "false"}</ReturnValue>')
    if return_value and type_xml:
        X(type_xml.rstrip('\r\n'))
    else:
        X(f'{indent}\t\t<Type/>')
    X(f'{indent}\t\t<ExpressionInDataSource>{esc_xml_text(expr)}</ExpressionInDataSource>')
    X(f'{indent}\t</Properties>')
    X(f'{indent}</Function>')


def emit_eds_table_properties(indent, src_name, table_name, t, char_xml, default_forms_xml):
    """Свойства таблицы: 38 узлов в порядке выгрузки платформы.

    char_xml и default_forms_xml — уже собранные блоки <Characteristics> и четыре слота
    <Default*Form>: их рендерит вызывающий навык своим эмиттером. Так тело не зависит
    от хелперов конкретного навыка и годится для копирования (check-inline-drift)."""
    i = indent
    t = t or {}
    tbl_synonym = t['synonym'] if t.get('synonym') is not None else split_camel_case(table_name)
    X(f'{i}<Name>{esc_xml_text(table_name)}</Name>')
    emit_mltext(i, 'Synonym', tbl_synonym)
    if t.get('comment'):
        X(f'{i}<Comment>{esc_xml_text(str(t["comment"]))}</Comment>')
    else:
        X(f'{i}<Comment/>')

    table_type = normalize_enum_value('TableType', str(t['tableType'])) if t.get('tableType') else 'Table'
    X(f'{i}<TableType>{table_type}</TableType>')
    # Имя в источнике по умолчанию равно имени объекта — так поступает и платформа.
    if t.get('nameInDataSource'):
        nids = str(t['nameInDataSource'])
    elif table_type == 'Expression':
        nids = ''
    else:
        nids = table_name
    X(f'{i}<NameInDataSource>{esc_xml_text(nids)}</NameInDataSource>' if nids else f'{i}<NameInDataSource/>')
    expr = str(t.get('expressionInDataSource') or t.get('expression') or '')
    X(f'{i}<ExpressionInDataSource>{esc_xml_text(expr)}</ExpressionInDataSource>' if expr else f'{i}<ExpressionInDataSource/>')
    X(f'{i}<TableDataType>{normalize_enum_value("TableDataType", str(t["tableDataType"])) if t.get("tableDataType") else "NonobjectData"}</TableDataType>')

    emit_eds_field_ref_list(i, 'KeyFields', t.get('keyFields'), src_name, table_name)
    emit_eds_field_ref_scalar(i, 'PresentationField', t.get('presentationField'), src_name, table_name)
    emit_eds_field_ref_scalar(i, 'ParentField', t.get('parentField'), src_name, table_name)
    # Признака незаполненного родителя отдельным узлом нет: NULL против «Заданного значения»
    # различаются формой самого значения (xsi:nil против типизированного).
    # ВАЖНО: платформа при загрузке XML сбрасывает заданное значение в пустую строку — проверено
    # на её собственной выгрузке. Задать его можно только интерактивно, поэтому дефолт у таблицы
    # с полем родителя — пустая строка (как после загрузки), а без него — nil.
    if t.get('parentField'):
        X(f'{i}<UnfilledParentValue xsi:type="xs:string"/>')
    else:
        X(f'{i}<UnfilledParentValue xsi:nil="true"/>')
    if char_xml:
        X(char_xml.rstrip('\r\n'))
    else:
        X(f'{i}<Characteristics/>')

    X(f'{i}<UseStandardCommands>{"false" if (not get_dsl_bool(t, ["useStandardCommands"], True)) else "true"}</UseStandardCommands>')
    X(f'{i}<QuickChoice>{"true" if get_dsl_bool(t, ["quickChoice"], False) else "false"}</QuickChoice>')
    # Ввод по строке: ключа нет → выводим из поля представления (так делает платформа при загрузке).
    # Явный список, в том числе пустой, уважаем как есть — отсюда presence-aware проверка.
    if 'inputByString' in t:
        ibs = t.get('inputByString')
    elif t.get('presentationField'):
        ibs = [t['presentationField']]
    else:
        ibs = None
    emit_eds_field_ref_list(i, 'InputByString', ibs, src_name, table_name)
    X(f'{i}<CreateOnInput>{get_enum_field(t, "createOnInput", "CreateOnInput") or "Auto"}</CreateOnInput>')
    X(f'{i}<SearchStringModeOnInputByString>{get_enum_field(t, "searchStringModeOnInputByString", "SearchStringModeOnInputByString") or "Begin"}</SearchStringModeOnInputByString>')
    X(f'{i}<ChoiceDataGetModeOnInputByString>{normalize_enum_value("ChoiceDataGetModeOnInputByString", str(t["choiceDataGetModeOnInputByString"])) if t.get("choiceDataGetModeOnInputByString") else "Directly"}</ChoiceDataGetModeOnInputByString>')
    X(f'{i}<ChoiceHistoryOnInput>{get_enum_field(t, "choiceHistoryOnInput", "ChoiceHistoryOnInput") or "Auto"}</ChoiceHistoryOnInput>')

    # Пустая строка — четыре слота всё равно обязаны быть: в свойствах таблицы их ровно 38.
    if default_forms_xml:
        X(default_forms_xml.rstrip('\r\n'))
    else:
        for form_tag in ('DefaultObjectForm', 'DefaultRecordForm', 'DefaultListForm', 'DefaultChoiceForm'):
            X(f'{i}<{form_tag}/>')
    for pres_tag in ('ObjectPresentation', 'ExtendedObjectPresentation', 'RecordPresentation',
                     'ExtendedRecordPresentation', 'ListPresentation', 'ExtendedListPresentation', 'Explanation'):
        key = pres_tag[0].lower() + pres_tag[1:]
        emit_mltext(i, pres_tag, t.get(key))
    X(f'{i}<IncludeHelpInContents>{"true" if get_dsl_bool(t, ["includeHelpInContents"], False) else "false"}</IncludeHelpInContents>')
    X(f'{i}<ReadOnly>{"true" if get_dsl_bool(t, ["readOnly"], False) else "false"}</ReadOnly>')
    X(f'{i}<TransactionsIsolationLevel>{normalize_enum_value("TransactionsIsolationLevel", str(t["transactionsIsolationLevel"])) if t.get("transactionsIsolationLevel") else "Auto"}</TransactionsIsolationLevel>')
    emit_eds_field_ref_scalar(i, 'DataVersionField', t.get('dataVersionField'), src_name, table_name)
    X(f'{i}<EditType>{get_enum_field(t, "editType", "EditType") or "InDialog"}</EditType>')
    emit_md_ref_list(i, 'BasedOn', t.get('basedOn'))
    emit_eds_field_ref_list(i, 'DataLockFields', t.get('dataLockFields'), src_name, table_name)
    X(f'{i}<DataLockControlMode>{t.get("dataLockControlMode") or "Automatic"}</DataLockControlMode>')


EDS_TABLE_GENERATED_TYPES = (
    ('ExternalDataSourceTableManager', 'Manager'),
    ('ExternalDataSourceTableObject', 'Object'),
    ('ExternalDataSourceTableRef', 'Ref'),
    ('ExternalDataSourceTableList', 'List'),
    ('ExternalDataSourceTableRecord', 'Record'),
    ('ExternalDataSourceTableRecordSet', 'RecordSet'),
    ('ExternalDataSourceTableRecordKey', 'RecordKey'),
    ('ExternalDataSourceTableRecordManager', 'RecordManager'),
)


def build_eds_table_xml(src_name, table_name, entry, fields_xml, char_xml, default_forms_xml):
    """Отдельный XML-документ таблицы. fields_xml, char_xml, default_forms_xml — уже собранные
    узлы: их рендерит вызывающий навык своими эмиттерами, поэтому тело не зависит от того,
    какой это навык.
    Возвращает строку: X пишет в общий список строк,
    поэтому «перехват» — запомнить длину, отдать эмиттерам, срезать добавленное
    (в ps1-порте тот же приём выражен через StringBuilder — различие рантаймов, не логики)."""
    before = len(lines)

    X('<?xml version="1.0" encoding="UTF-8"?>')
    X(f'<MetaDataObject {xmlns_decl} version="{format_version}">')
    X(f'\t<Table uuid="{new_uuid()}">')
    # InternalInfo у таблицы эмитится здесь, а не через generated_types: имя элемента
    # трёхчастное (Префикс.Источник.Таблица), общая карта такой формы не знает.
    X('\t\t<InternalInfo>')
    for prefix, category in EDS_TABLE_GENERATED_TYPES:
        X(f'\t\t\t<xr:GeneratedType name="{prefix}.{src_name}.{table_name}" category="{category}">')
        X(f'\t\t\t\t<xr:TypeId>{new_uuid()}</xr:TypeId>')
        X(f'\t\t\t\t<xr:ValueId>{new_uuid()}</xr:ValueId>')
        X('\t\t\t</xr:GeneratedType>')
    X('\t\t</InternalInfo>')

    X('\t\t<Properties>')
    emit_eds_table_properties('\t\t\t', src_name, table_name, entry['props'], char_xml, default_forms_xml)
    X('\t\t</Properties>')

    if fields_xml:
        X('\t\t<ChildObjects>')
        X(fields_xml.rstrip('\r\n'))
        X('\t\t</ChildObjects>')
    else:
        X('\t\t<ChildObjects/>')
    X('\t</Table>')
    X('</MetaDataObject>')

    chunk = '\r\n'.join(lines[before:])
    del lines[before:]
    return chunk


def resolve_operation_key(key):
    k = key.lower().strip()
    return operation_synonyms.get(k)


def resolve_child_type_key(key):
    k = key.lower().strip()
    return child_type_synonyms.get(k)


# ============================================================
# Inline mode converter
# ============================================================


def split_by_comma_outside_parens(s):
    result = []
    depth = 0
    current = ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            result.append(current)
            current = ""
        else:
            current += ch
    if current:
        result.append(current)
    return result


def convert_inline_to_definition(operation, value):
    """Convert inline -Operation + -Value to a definition dict."""
    op_parts = operation.split("-", 1)
    op = op_parts[0]       # add, remove, modify, set
    target = op_parts[1]   # attribute, ts, owner, owners, property, etc.

    # Complex property targets
    complex_target_map = {
        "owner": "Owners", "owners": "Owners",
        "registerRecord": "RegisterRecords", "registerRecords": "RegisterRecords",
        "basedOn": "BasedOn",
        "inputByString": "InputByString",
        "dataLockField": "DataLockFields", "dataLockFields": "DataLockFields",
        "registeredDocument": "RegisteredDocuments", "registeredDocuments": "RegisteredDocuments",
    }

    if target in complex_target_map:
        prop_name = complex_target_map[target]
        values = [v.strip() for v in value.split(";;") if v.strip()]
        # For InputByString, auto-prefix with MetaType.Name.
        if prop_name == "InputByString":
            prefix = f"{obj_type}.{obj_name}."
            meta_types = (
                "Catalog", "Document", "InformationRegister", "AccumulationRegister",
                "AccountingRegister", "CalculationRegister", "ChartOfCharacteristicTypes",
                "ChartOfCalculationTypes", "ChartOfAccounts", "ExchangePlan",
                "BusinessProcess", "Task", "Enum", "Report", "DataProcessor",
            )
            new_values = []
            for v in values:
                if "." not in v:
                    new_values.append(f"{prefix}{v}")
                elif not re.match(r"^(" + "|".join(meta_types) + r")\.", v):
                    new_values.append(f"{prefix}{v}")
                else:
                    new_values.append(v)
            values = new_values
        complex_action = "set" if op == "set" else op
        return {"_complex": [{"action": complex_action, "property": prop_name, "values": values}]}

    # Предопределённые (Ext/Predefined.xml) — отдельный файл; строим { <op>: { predefined: [...] } }.
    if target == "predefined":
        items = [v.strip() for v in value.split(";;") if v.strip()]
        return {op: {"predefined": items}}

    # TS attribute operations: dot notation "TSName.AttrDef"
    if target == "ts-attribute":
        items = [v.strip() for v in value.split(";;") if v.strip()]
        # Group by TS name
        ts_groups = {}
        ts_order = []
        for item in items:
            dot_idx = item.find(".")
            if dot_idx <= 0:
                die(f"Invalid ts-attribute format (expected TSName.AttrDef): {item}")
            ts_name = item[:dot_idx].strip()
            rest = item[dot_idx + 1:].strip()
            if ts_name not in ts_groups:
                ts_groups[ts_name] = []
                ts_order.append(ts_name)
            ts_groups[ts_name].append(rest)

        # Build: { modify: { tabularSections: { TSName: { add/remove/modify: ... } } } }
        ts_mod_obj = {}
        for ts_name in ts_order:
            ts_changes = {}
            if op == "add":
                ts_changes["add"] = ts_groups[ts_name]
            elif op == "remove":
                ts_changes["remove"] = ts_groups[ts_name]
            elif op == "modify":
                attr_mod_obj = {}
                for elem_def in ts_groups[ts_name]:
                    colon_idx = elem_def.find(":")
                    if colon_idx <= 0:
                        die(f"Invalid modify format (expected Name: key=val): {elem_def}")
                    elem_name = elem_def[:colon_idx].strip()
                    changes_part = elem_def[colon_idx + 1:].strip()
                    changes_obj = {}
                    change_pairs = split_by_comma_outside_parens(changes_part)
                    for cp in change_pairs:
                        cp = cp.strip()
                        eq_idx = cp.find("=")
                        if eq_idx > 0:
                            ck = cp[:eq_idx].strip()
                            cv = cp[eq_idx + 1:].strip()
                            changes_obj[ck] = cv
                    attr_mod_obj[elem_name] = changes_obj
                ts_changes["modify"] = attr_mod_obj
            ts_mod_obj[ts_name] = ts_changes

        return {"modify": {"tabularSections": ts_mod_obj}}

    # Target -> JSON DSL child type
    target_map = {
        "attribute": "attributes",
        "ts": "tabularSections",
        "dimension": "dimensions",
        "resource": "resources",
        "enumValue": "enumValues",
        "column": "columns",
        "form": "forms",
        "template": "templates",
        "command": "commands",
        "property": "properties",
    }

    child_type = target_map.get(target)
    if not child_type:
        die(f"Unknown inline target: {target}")

    definition = {}

    if op == "add":
        items = []
        if child_type == "tabularSections":
            # TS format: "TSName: attr1_shorthand, attr2_shorthand, ..."
            ts_values = [v.strip() for v in value.split(";;") if v.strip()]
            for ts_val in ts_values:
                colon_idx = ts_val.find(":")
                if colon_idx > 0:
                    ts_name = ts_val[:colon_idx].strip()
                    attrs_part = ts_val[colon_idx + 1:].strip()
                    # Split attrs by comma (paren-aware), reassemble if part doesn't start with "Name:"
                    raw_parts = split_by_comma_outside_parens(attrs_part)
                    attr_strs = []
                    current = ""
                    for rp in raw_parts:
                        rp = rp.strip()
                        if current and re.match(r"^[А-Яа-яЁёA-Za-z_]\w*\s*:", rp):
                            attr_strs.append(current)
                            current = rp
                        elif current:
                            current += f", {rp}"
                        else:
                            current = rp
                    if current:
                        attr_strs.append(current)
                    items.append({"name": ts_name, "attrs": attr_strs})
                else:
                    # Just a name, no attrs
                    items.append(ts_val)
        else:
            # Batch split by ;;
            items = [v.strip() for v in value.split(";;") if v.strip()]
        definition["add"] = {child_type: items}

    elif op == "remove":
        items = [v.strip() for v in value.split(";;") if v.strip()]
        definition["remove"] = {child_type: items}

    elif op == "modify":
        if child_type == "properties":
            # "CodeLength=11 ;; DescriptionLength=150"
            kv_pairs = [v.strip() for v in value.split(";;") if v.strip()]
            props_obj = {}
            for kv in kv_pairs:
                eq_idx = kv.find("=")
                if eq_idx > 0:
                    k = kv[:eq_idx].strip()
                    v = kv[eq_idx + 1:].strip()
                    props_obj[k] = v
                else:
                    die(f"Invalid property format (expected Key=Value): {kv}")
            definition["modify"] = {"properties": props_obj}
        else:
            # "ElementName: key=val, key=val ;; Element2: key=val"
            elem_defs = [v.strip() for v in value.split(";;") if v.strip()]
            child_mod_obj = {}
            for elem_def in elem_defs:
                colon_idx = elem_def.find(":")
                if colon_idx <= 0:
                    die(f"Invalid modify format (expected Name: key=val): {elem_def}")
                elem_name = elem_def[:colon_idx].strip()
                changes_part = elem_def[colon_idx + 1:].strip()
                changes_obj = {}
                change_pairs = split_by_comma_outside_parens(changes_part)
                for cp in change_pairs:
                    cp = cp.strip()
                    eq_idx = cp.find("=")
                    if eq_idx > 0:
                        ck = cp[:eq_idx].strip()
                        cv = cp[eq_idx + 1:].strip()
                        changes_obj[ck] = cv
                child_mod_obj[elem_name] = changes_obj
            definition["modify"] = {child_type: child_mod_obj}

    return definition


# ============================================================
# ADD operations
# ============================================================


def find_insertion_point(xml_tag, parsed, kind=None):
    """Find reference node for insertion. Returns element or None (meaning append).
    kind — вид владельца контейнера для канона (по умолчанию вид объекта; для ТЧ — TabularSection)."""
    if child_objects_el is None:
        return None

    # Positional: after/before
    after_name = parsed.get("after", "")
    before_name = parsed.get("before", "")

    if after_name:
        after_el = find_element_by_name(child_objects_el, xml_tag, after_name)
        if after_el is not None:
            # Insert after = insert before the next element sibling, какого бы вида он ни был:
            # за последним элементом группы идёт уже следующая группа, а не конец ChildObjects
            nxt = after_el.getnext()
            while nxt is not None and not isinstance(nxt.tag, str):
                nxt = nxt.getnext()
            return nxt
        else:
            warn(f"after='{after_name}': element '{after_name}' not found in {xml_tag}, using default position")

    if before_name:
        before_el = find_element_by_name(child_objects_el, xml_tag, before_name)
        if before_el is not None:
            return before_el
        warn(f"before='{before_name}': element '{before_name}' not found in {xml_tag}, using default position")

    # Default: after last element of this type, or in canonical position of the owner kind
    return find_child_anchor(child_objects_el, xml_tag, kind or obj_type)


def process_add(add_def):
    global add_count

    for raw_key, items in add_def.items():
        if raw_key in ('predefined', 'предопределенные', 'предопределённые'):
            add_predefined_items(items)
            continue
        child_type = resolve_child_type_key(raw_key)

        if not child_type:
            die(f"Unknown add child type: {raw_key}")

        # Validate allowed. Проверяем НАЛИЧИЕ ключа, а не истинность списка: пустой список
        # (объект без допустимых детей) трактовался как «ограничений нет», и чужой ребёнок
        # молча записывался в объект.
        if obj_type in valid_child_types:
            if child_type not in valid_child_types[obj_type]:
                die(f"{child_type} not allowed for {obj_type}")

        xml_tag = child_type_to_xml_tag.get(child_type)
        if not xml_tag:
            die(f"No XML tag mapping for {child_type}")

        ensure_child_objects_open()
        indent = get_child_indent(child_objects_el)
        existing_names = get_all_child_names()

        if child_type == "attributes":
            for item in items:
                parsed = parse_attribute_shorthand(item)
                if parsed["name"] in existing_names:
                    warn(f"Attribute '{parsed['name']}' already exists, skipping")
                    continue
                context = get_attribute_context()
                fragment_xml = build_attribute_fragment(parsed, context, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Attribute", parsed)
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added attribute: {parsed['name']}")
                add_count += 1
                existing_names[parsed["name"]] = "Attribute"

        elif child_type == "tables":
            # Таблица внешнего источника — ОТДЕЛЬНЫЙ файл рядом с файлом источника плюс имя
            # в его ChildObjects. Единственная операция навыка, создающая файл: без неё
            # добавить таблицу в существующий источник было нечем (пересборка источника
            # целиком меняет его uuid и оставляет файлы выброшенных таблиц сиротами).
            src_dir = os.path.join(os.path.dirname(resolved_path), obj_name)
            tables_dir = os.path.join(src_dir, "Tables")
            for tbl_name, entry in get_eds_tables(items).items():
                # Характеристики и слоты форм точечным добавлением не задаются: первые требуют
                # эмиттера характеристик (живёт в meta-compile), вторые назначает form-add при
                # добавлении формы. Молча проглотить ключ нельзя — модель решит, что он сработал.
                tv = entry['props'] or {}
                bad_key = next((k for k in ('characteristics', 'defaultObjectForm', 'defaultRecordForm',
                                            'defaultListForm', 'defaultChoiceForm') if tv.get(k)), None)
                if bad_key:
                    die(f"Ключ '{bad_key}' не поддержан при добавлении таблицы: форму назначает навык form-add, характеристики — навык meta-compile.")
                if tbl_name in existing_names:
                    warn(f"Table '{tbl_name}' already exists, skipping")
                    continue
                table_path = os.path.join(tables_dir, f"{tbl_name}.xml")
                if exists_pending_or_file(table_path):
                    warn(f"\u0424\u0430\u0439\u043b \u0442\u0430\u0431\u043b\u0438\u0446\u044b \u0443\u0436\u0435 \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u0443\u0435\u0442: {table_path} \u2014 \u043f\u0440\u043e\u043f\u0443\u0441\u043a\u0430\u044e")
                    continue
                field_parts = []
                for f in entry["fields"]:
                    field_parts.append(build_attribute_fragment(parse_attribute_shorthand(f), "eds-field", "\t\t\t", "Field"))
                fields_xml = "\r\n".join(field_parts)
                table_xml = build_eds_table_xml(obj_name, tbl_name, entry, fields_xml, '', '')
                pending_writes[table_path] = table_xml.rstrip("\r\n")
                nodes = import_fragment(f"{indent}<Table>{esc_xml_text(tbl_name)}</Table>")
                ref_node = find_insertion_point("Table", {"name": tbl_name})
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added table: {tbl_name} ({table_path})")
                add_count += 1
                existing_names[tbl_name] = "Table"

        elif child_type == "functions":
            # Функция живёт узлом внутри файла источника — отдельного файла у неё нет.
            for fn_name, fn_val in items.items():
                if fn_name in existing_names:
                    warn(f"Function '{fn_name}' already exists, skipping")
                    continue
                if isinstance(fn_val, str):
                    fn_returns, fn_no_value = "String", False
                else:
                    fn_returns = str(fn_val.get("returns") or fn_val.get("returnType") or "String")
                    fn_no_value = fn_val.get("returnValue") is not None and fn_val.get("returnValue") is not True
                fn_type_xml = "" if fn_no_value else build_value_type_xml(f"{indent}\t\t", fn_returns)
                before = len(lines)
                emit_eds_function(indent, fn_name, fn_val, fn_type_xml)
                fragment_xml = "\r\n".join(lines[before:])
                del lines[before:]
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Function", {"name": fn_name})
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added function: {fn_name}")
                add_count += 1
                existing_names[fn_name] = "Function"

        elif child_type == "fields":
            # Поле таблицы внешнего источника: тот же парсер реквизита, свой тег и контекст.
            for item in items:
                parsed = parse_attribute_shorthand(item)
                if parsed["name"] in existing_names:
                    warn(f"Field '{parsed['name']}' already exists, skipping")
                    continue
                fragment_xml = build_attribute_fragment(parsed, "eds-field", indent, "Field")
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Field", parsed)
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added field: {parsed['name']}")
                add_count += 1
                existing_names[parsed["name"]] = "Field"

        elif child_type == "tabularSections":
            for item in items:
                if isinstance(item, str):
                    ts_name = item
                    ts_def = {"name": item}
                else:
                    ts_name = str(item.get("name", ""))
                    ts_def = item
                if ts_name in existing_names:
                    warn(f"TabularSection '{ts_name}' already exists, skipping")
                    continue
                fragment_xml = build_tabular_section_fragment(ts_def, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("TabularSection", {"after": "", "before": ""})
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added tabular section: {ts_name}")
                add_count += 1
                existing_names[ts_name] = "TabularSection"

        elif child_type == "dimensions":
            for item in items:
                parsed = parse_attribute_shorthand(item)
                if parsed["name"] in existing_names:
                    warn(f"Dimension '{parsed['name']}' already exists, skipping")
                    continue
                fragment_xml = build_dimension_fragment(parsed, obj_type, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Dimension", parsed)
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added dimension: {parsed['name']}")
                add_count += 1
                existing_names[parsed["name"]] = "Dimension"

        elif child_type == "resources":
            for item in items:
                parsed = parse_attribute_shorthand(item)
                if parsed["name"] in existing_names:
                    warn(f"Resource '{parsed['name']}' already exists, skipping")
                    continue
                fragment_xml = build_resource_fragment(parsed, obj_type, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Resource", parsed)
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added resource: {parsed['name']}")
                add_count += 1
                existing_names[parsed["name"]] = "Resource"

        elif child_type == "enumValues":
            for item in items:
                parsed = parse_enum_value_shorthand(item)
                if parsed["name"] in existing_names:
                    warn(f"EnumValue '{parsed['name']}' already exists, skipping")
                    continue
                fragment_xml = build_enum_value_fragment(parsed, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("EnumValue", parsed)
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added enum value: {parsed['name']}")
                add_count += 1
                existing_names[parsed["name"]] = "EnumValue"

        elif child_type == "columns":
            for item in items:
                if isinstance(item, str):
                    col_name = item
                else:
                    col_name = str(item.get("name", ""))
                if col_name in existing_names:
                    warn(f"Column '{col_name}' already exists, skipping")
                    continue
                fragment_xml = build_column_fragment(item, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Column", {"after": "", "before": ""})
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added column: {col_name}")
                add_count += 1
                existing_names[col_name] = "Column"

        elif child_type in ("forms", "templates"):
            # Форма и макет регистрируются голым текстом (<Form>Имя</Form>) и требуют ещё и
            # собственных файлов. И то и другое делают form-add / template-add -- дублировать
            # эту ответственность здесь нельзя: получится висячая регистрация без файла.
            skill_name = "form-add" if child_type == "forms" else "template-add"
            what_name = "Форму" if child_type == "forms" else "Макет"
            die(
                f"{what_name} добавляет навык {skill_name} "
                "(он создаёт и файл, и запись в ChildObjects). "
                "meta-edit этого не делает."
            )

        elif child_type == "commands":
            for item in items:
                if isinstance(item, str):
                    item_name = item
                else:
                    item_name = str(item.get("name", ""))
                if item_name in existing_names:
                    warn(f"Command '{item_name}' already exists, skipping")
                    continue
                if item_name.lower() in reserved_command_names().get(obj_type, set()):
                    die(f"meta-edit: имя команды '{item_name}' совпадает со стандартной командой объекта '{obj_type}'. Выберите другое имя.")
                # У команды есть модуль обработчика (Commands/<Имя>/Ext/CommandModule.bsl) — в корпусе
                # он есть у всех команд без исключения. Пишем ту же заготовку, что и meta-compile.
                cmd_ext_dir = os.path.join(os.path.dirname(resolved_path), obj_name, "Commands", item_name, "Ext")
                cmd_mod_path = os.path.join(cmd_ext_dir, "CommandModule.bsl")
                pending_writes[cmd_mod_path] = ("&НаКлиенте\r\nПроцедура ОбработкаКоманды(ПараметрКоманды, ПараметрыВыполненияКоманды)\r\n\r\n\t// Вставьте обработчик команды.\r\n\r\nКонецПроцедуры\r\n")
                fragment_xml = build_command_fragment(item_name, indent)
                nodes = import_fragment(fragment_xml)
                ref_node = find_insertion_point("Command", {"after": "", "before": ""})
                for node in nodes:
                    insert_before_element(child_objects_el, node, ref_node, indent)
                info(f"Added command: {item_name} ({cmd_mod_path})")
                add_count += 1
                existing_names[item_name] = "Command"

# ============================================================
# REMOVE operations
# ============================================================


def process_remove(remove_def):
    global remove_count

    for raw_key, names in remove_def.items():
        child_type = resolve_child_type_key(raw_key)

        if not child_type:
            die(f"Unknown remove child type: {raw_key}")
        if child_type == "properties":
            die("Cannot remove properties -- use modify instead")
        if child_type in ("forms", "templates"):
            # Снять регистрацию мало — надо удалить и файлы; это делают form-remove / template-remove.
            skill_name = "form-remove" if child_type == "forms" else "template-remove"
            what_name = "Форму" if child_type == "forms" else "Макет"
            die(
                f"{what_name} удаляет навык {skill_name} "
                "(он убирает и файлы, и запись в ChildObjects). "
                "meta-edit этого не делает."
            )

        xml_tag = child_type_to_xml_tag.get(child_type)
        if not xml_tag or child_objects_el is None:
            warn(f"No ChildObjects or unknown tag for {child_type}")
            continue

        for name in names:
            name_str = str(name)
            el = find_element_by_name(child_objects_el, xml_tag, name_str)
            if el is None:
                warn(f"{xml_tag} '{name_str}' not found, skipping remove")
                continue
            remove_node_with_whitespace(el)
            info(f"Removed {xml_tag.lower()}: {name_str}")
            remove_count += 1

    # Collapse if empty
    collapse_child_objects_if_empty()


# ============================================================
# MODIFY operations
# ============================================================


def modify_properties(props_def):
    global modify_count

    for raw_prop_name, prop_value in props_def.items():
        is_type_add = bool(re.match(r"^type\s*\+$", str(raw_prop_name), re.IGNORECASE))
        prop_name = "Type" if is_type_add else canonical_name(raw_prop_name, list(known_object_props) + list(complex_property_map))
        # Свойство-список: наличие элемента решает get_list_property_element (тип объекта, заимствование)
        if prop_name in complex_property_map:
            values_list = []
            if isinstance(prop_value, list):
                values_list = [str(v) for v in prop_value]
            else:
                values_list = [v.strip() for v in str(prop_value).split(";;") if v.strip()]
            set_complex_property(prop_name, values_list)
            continue

        # Find the property element in Properties
        prop_el = None
        for child in properties_el:
            if localname(child) == prop_name:
                prop_el = child
                break

        if prop_el is None:
            # create-if-missing: известное свойство создаём (порядок 1С терпит); неизвестное → ошибка (опечатка)
            if prop_name not in known_object_props:
                print(f"meta-edit: modify-property: неизвестное свойство '{prop_name}' — нет такого свойства объекта (опечатка?)", file=sys.stderr)
                sys.exit(1)
            new_nodes = import_fragment(f"<{prop_name}/>")
            if new_nodes:
                insert_property_in_order(properties_el, new_nodes[0], None, prop_name)
                prop_el = new_nodes[0]
            else:
                die(f"Property '{prop_name}': could not create element")

        # Многоязычная строка (синоним, представления, пояснение…): простой текст в таком теге платформа
        # не загружает. Узел заменяется целиком — и пустой, и уже заполненный.
        if prop_name in local_string_object_props:
            ml_nodes = import_fragment(build_mltext_xml(get_child_indent(properties_el), prop_name, prop_value))
            if ml_nodes:
                idx = list(properties_el).index(prop_el)
                ml_nodes[0].tail = prop_el.tail
                properties_el.insert(idx + 1, ml_nodes[0])
                remove_node_with_whitespace(prop_el)
                shown = '; '.join(f"{k}: {v}" for k, v in prop_value.items()) if isinstance(prop_value, dict) else str(prop_value)
                info(f"Modified property: {prop_name} = {shown}")
                modify_count += 1
            continue

        # Handle boolean values
        value_str = str(prop_value)
        if isinstance(prop_value, bool):
            value_str = "true" if prop_value else "false"

        # Structural value-type property (корневой <Type> у Константы, ПВХ) —
        # перестроить дескриптор типа через build_value_type_xml (не расплющивать в скаляр)
        if prop_name == "Type":
            if is_type_add:
                if add_type_to_target(obj_element, properties_el, prop_value, object_is_adopted(), f"Type of {obj_type}.{obj_name}"):
                    modify_count += 1
                continue
            if object_is_adopted():
                die(f"type= replaces the type of an own property only; the type of borrowed {obj_type}.{obj_name} is inherited from the main configuration — use type+= to add types")
            type_indent = get_child_indent(properties_el)
            new_type_xml = build_value_type_xml(type_indent, value_str)
            new_type_nodes = import_fragment(new_type_xml)
            if new_type_nodes:
                type_idx = list(properties_el).index(prop_el)
                new_type_nodes[0].tail = prop_el.tail
                properties_el.insert(type_idx + 1, new_type_nodes[0])
                remove_node_with_whitespace(prop_el)
                info(f"Modified property: Type = {value_str}")
                modify_count += 1
            continue

        # Guard: не расплющивать структурное свойство (с дочерними узлами) в скалярный текст —
        # это молча повредит XML. Завершаем ошибкой ДО записи файла.
        if len(list(prop_el)) > 0:
            print(f"meta-edit: modify-property: свойство '{prop_name}' структурное (содержит дочерние узлы) — установка скалярного текста повредит XML; не поддерживается", file=sys.stderr)
            sys.exit(1)

        # Значение свойства-перечисления приводим к канону (как это делает meta-compile): иначе
        # в XML уезжает то, что дала модель, и платформа отвергает выгрузку уже при загрузке.
        # Неизвестное свойство функция пропускает как есть, неизвестное значение — отвергает.
        # QuickChoice константы и общего реквизита — перечисление: булево → Use/DontUse, как в meta-compile.
        qcb = quick_choice_from_bool(prop_value) if prop_name == 'QuickChoice' and f"{obj_type}.QuickChoice" in valid_enum_values else None
        value_str = qcb or normalize_enum_value(prop_name, value_str)

        # Set inner text — clear children first, set text
        for ch in list(prop_el):
            prop_el.remove(ch)
        prop_el.text = value_str
        info(f"Modified property: {prop_name} = {value_str}")
        modify_count += 1

        # Код/номер нулевой длины не может стоять во вводе по строке: платформа отвергает загрузку —
        # «Указано неверное поле для ввода по строке: Код/Номер». Убираем поле вслед за длиной.
        if prop_name in ('CodeLength', 'NumberLength') and value_str.strip() == '0':
            std_attr = 'Code' if prop_name == 'CodeLength' else 'Number'
            ib_el = next((c for c in properties_el if isinstance(c.tag, str) and localname(c) == 'InputByString'), None)
            if ib_el is not None:
                cur = [(c.text or '').strip() for c in ib_el if isinstance(c.tag, str)]
                keep = [v for v in cur if not v.endswith(f'.StandardAttribute.{std_attr}')]
                if len(keep) < len(cur):
                    set_complex_property('InputByString', keep)
                    info(f"InputByString: removed StandardAttribute.{std_attr} ({prop_name}=0 — a zero-length field cannot be an input-by-string field)")


def modify_child_elements(modify_def, child_type):
    global add_count, remove_count, modify_count, child_objects_el

    xml_tag = child_type_to_xml_tag.get(child_type)
    if not xml_tag or child_objects_el is None:
        die(f"No ChildObjects or unknown tag for {child_type}")

    for elem_name, changes in modify_def.items():
        el = find_element_by_name(child_objects_el, xml_tag, elem_name)
        if el is None:
            # ТЧ заимствованного объекта появляется в расширении только заимствованием — подсказать как
            hint = ""
            belonging = find_property_element("ObjectBelonging")
            if xml_tag == "TabularSection" and belonging is not None and (belonging.text or "") == "Adopted":
                hint = (f" — in an extension, borrow it first: cfe-borrow -Object "
                        f"{obj_type}.{obj_name}.TabularSection.{elem_name}")
            die(f"{xml_tag} '{elem_name}' not found for modify{hint}")

        # Find Properties inside the element
        props_el = None
        for gc in el:
            if localname(gc) == "Properties":
                props_el = gc
                break
        if props_el is None:
            die(f"{xml_tag} '{elem_name}': no Properties element found")

        for change_prop, change_value in changes.items():
            change_prop = canonical_name(change_prop, child_modify_keys + list(known_child_props))
            # TS child attribute operations (add/remove/modify attrs inside a TabularSection)
            if xml_tag == "TabularSection" and change_prop in ("add", "remove", "modify"):
                # Find ChildObjects inside this TS element
                ts_child_obj_el = None
                for gc in el:
                    if localname(gc) == "ChildObjects":
                        ts_child_obj_el = gc
                        break

                if change_prop == "add":
                    if ts_child_obj_el is None:
                        die(f"TS '{elem_name}' has no ChildObjects element, cannot add attributes")
                    # Ensure ChildObjects is open (not self-closing empty)
                    has_ts_child_elements = any(True for _ in ts_child_obj_el)
                    if not has_ts_child_elements:
                        ts_co_indent = get_child_indent(el)
                        ts_child_obj_el.text = "\r\n" + ts_co_indent
                    attr_defs = change_value if isinstance(change_value, list) else [change_value]
                    for attr_def in attr_defs:
                        parsed = parse_attribute_shorthand(attr_def)
                        existing = find_element_by_name(ts_child_obj_el, "Attribute", parsed["name"])
                        if existing is not None:
                            warn(f"Attribute '{parsed['name']}' already exists in TS '{elem_name}', skipping")
                            continue
                        ts_attr_indent = get_child_indent(ts_child_obj_el)
                        ts_attr_context = "processor-tabular" if obj_type in ("DataProcessor", "Report", "ExternalDataProcessor", "ExternalReport") else "tabular"
                        fragment_xml = build_attribute_fragment(parsed, ts_attr_context, ts_attr_indent)
                        nodes = import_fragment(fragment_xml)
                        saved_co = child_objects_el
                        child_objects_el = ts_child_obj_el
                        ref_node = find_insertion_point("Attribute", parsed, "TabularSection")
                        child_objects_el = saved_co
                        for node in nodes:
                            insert_before_element(ts_child_obj_el, node, ref_node, ts_attr_indent)
                        info(f"Added attribute to TS '{elem_name}': {parsed['name']}")
                        add_count += 1

                elif change_prop == "remove":
                    if ts_child_obj_el is None:
                        warn(f"TS '{elem_name}' has no ChildObjects, cannot remove attributes")
                        continue
                    attr_names = change_value if isinstance(change_value, list) else [change_value]
                    for attr_name in attr_names:
                        attr_el = find_element_by_name(ts_child_obj_el, "Attribute", str(attr_name))
                        if attr_el is None:
                            warn(f"Attribute '{attr_name}' not found in TS '{elem_name}', skipping")
                            continue
                        remove_node_with_whitespace(attr_el)
                        info(f"Removed attribute from TS '{elem_name}': {attr_name}")
                        remove_count += 1

                elif change_prop == "modify":
                    if ts_child_obj_el is None:
                        die(f"TS '{elem_name}' has no ChildObjects, cannot modify attributes")
                    # Temporarily swap childObjectsEl and recurse
                    saved_child_obj_el = child_objects_el
                    child_objects_el = ts_child_obj_el
                    modify_child_elements(change_value, "attributes")
                    child_objects_el = saved_child_obj_el

                continue  # Skip normal property modification

            if change_prop == "name":
                # Rename
                name_el = None
                for gc in props_el:
                    if localname(gc) == "Name":
                        name_el = gc
                        break
                if name_el is not None:
                    old_name = (name_el.text or "").strip()
                    new_name = str(change_value)
                    if xml_tag == "Command" and new_name.lower() in reserved_command_names().get(obj_type, set()):
                        die(f"meta-edit: имя команды '{new_name}' совпадает со стандартной командой объекта '{obj_type}'. Выберите другое имя.")
                    name_el.text = new_name

                    # Update Synonym if it was auto-generated
                    old_synonym = split_camel_case(old_name)
                    syn_el = None
                    for gc in props_el:
                        if localname(gc) == "Synonym":
                            syn_el = gc
                            break
                    if syn_el is not None:
                        # Check if current synonym matches auto-generated from old name
                        current_syn = ""
                        for item_el in syn_el:
                            if localname(item_el) == "item":
                                for gc in item_el:
                                    if localname(gc) == "content":
                                        current_syn = (gc.text or "").strip()
                        # Без учёта регистра: авто-синоним «ИНН» против разбивки «Инн» (так в PS-мастере)
                        if current_syn.lower() == old_synonym.lower() or not current_syn:
                            new_synonym = split_camel_case(new_name)
                            syn_indent = get_child_indent(props_el)
                            new_syn_xml = build_mltext_xml(syn_indent, "Synonym", new_synonym)
                            new_syn_nodes = import_fragment(new_syn_xml)
                            if new_syn_nodes:
                                # Insert new synonym after old, then remove old
                                syn_idx = list(props_el).index(syn_el)
                                new_syn_nodes[0].tail = syn_el.tail
                                props_el.insert(syn_idx + 1, new_syn_nodes[0])
                                remove_node_with_whitespace(syn_el)

                    info(f"Renamed {xml_tag}: {old_name} -> {new_name}")
                    modify_count += 1

            elif change_prop == "type+":
                is_adopted = test_props_adopted(props_el)
                if add_type_to_target(el, props_el, change_value, is_adopted, f"{xml_tag} '{elem_name}'"):
                    modify_count += 1

            elif change_prop == "type":
                if test_props_adopted(props_el):
                    die(f"type= replaces the type of an own property only; the type of borrowed {xml_tag} '{elem_name}' is inherited from the main configuration — use type+= to add types")
                # Change type
                type_el = None
                for gc in props_el:
                    if localname(gc) == "Type":
                        type_el = gc
                        break
                new_type_str = str(change_value)
                type_indent = get_child_indent(props_el)
                new_type_xml = build_value_type_xml(type_indent, new_type_str)
                new_type_nodes = import_fragment(new_type_xml)

                if type_el is not None and new_type_nodes:
                    type_idx = list(props_el).index(type_el)
                    new_type_nodes[0].tail = type_el.tail
                    props_el.insert(type_idx + 1, new_type_nodes[0])
                    remove_node_with_whitespace(type_el)
                elif new_type_nodes:
                    # No existing Type -- insert after Comment
                    comment_el = None
                    for gc in props_el:
                        if localname(gc) == "Comment":
                            comment_el = gc
                            break
                    if comment_el is not None:
                        comment_idx = list(props_el).index(comment_el)
                        nxt = comment_el.getnext()
                        insert_before_element(props_el, new_type_nodes[0], nxt, type_indent)

                # Also update FillValue if present
                fill_val_el = None
                for gc in props_el:
                    if localname(gc) == "FillValue":
                        fill_val_el = gc
                        break
                if fill_val_el is not None:
                    fill_indent = get_child_indent(props_el)
                    new_fill_xml = build_fill_value_xml(fill_indent, new_type_str)
                    new_fill_nodes = import_fragment(new_fill_xml)
                    if new_fill_nodes:
                        fill_idx = list(props_el).index(fill_val_el)
                        new_fill_nodes[0].tail = fill_val_el.tail
                        props_el.insert(fill_idx + 1, new_fill_nodes[0])
                        remove_node_with_whitespace(fill_val_el)

                info(f"Changed type of {xml_tag} '{elem_name}': {new_type_str}")
                modify_count += 1

            elif change_prop == "synonym":
                syn_el = None
                for gc in props_el:
                    if localname(gc) == "Synonym":
                        syn_el = gc
                        break
                syn_indent = get_child_indent(props_el)
                new_syn_xml = build_mltext_xml(syn_indent, "Synonym", str(change_value))
                new_syn_nodes = import_fragment(new_syn_xml)
                if syn_el is not None and new_syn_nodes:
                    syn_idx = list(props_el).index(syn_el)
                    new_syn_nodes[0].tail = syn_el.tail
                    props_el.insert(syn_idx + 1, new_syn_nodes[0])
                    remove_node_with_whitespace(syn_el)
                info(f"Changed synonym of {xml_tag} '{elem_name}': {change_value}")
                modify_count += 1

            elif change_prop == "Format":
                if set_attr_property_element(props_el, "Format", build_mltext_xml(get_child_indent(props_el), "Format", str(change_value))):
                    info(f"Set {xml_tag} '{elem_name}'.Format")
                    modify_count += 1
            elif change_prop == "EditFormat":
                if set_attr_property_element(props_el, "EditFormat", build_mltext_xml(get_child_indent(props_el), "EditFormat", str(change_value))):
                    info(f"Set {xml_tag} '{elem_name}'.EditFormat")
                    modify_count += 1
            elif change_prop == "ToolTip":
                if set_attr_property_element(props_el, "ToolTip", build_mltext_xml(get_child_indent(props_el), "ToolTip", str(change_value))):
                    info(f"Set {xml_tag} '{elem_name}'.ToolTip")
                    modify_count += 1
            elif change_prop == "ChoiceForm":
                if set_attr_property_element(props_el, "ChoiceForm", f"<ChoiceForm>{esc_xml_text(str(change_value))}</ChoiceForm>"):
                    info(f"Set {xml_tag} '{elem_name}'.ChoiceForm")
                    modify_count += 1
            elif change_prop == "MinValue":
                if set_attr_property_element(props_el, "MinValue", build_min_max_value_xml("MinValue", change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.MinValue")
                    modify_count += 1
            elif change_prop == "MaxValue":
                if set_attr_property_element(props_el, "MaxValue", build_min_max_value_xml("MaxValue", change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.MaxValue")
                    modify_count += 1
            elif change_prop == "LinkByType":
                if set_attr_property_element(props_el, "LinkByType", build_link_by_type_xml(get_child_indent(props_el), change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.LinkByType")
                    modify_count += 1
            elif change_prop == "ChoiceParameterLinks":
                if set_attr_property_element(props_el, "ChoiceParameterLinks", build_choice_parameter_links_xml(get_child_indent(props_el), change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.ChoiceParameterLinks")
                    modify_count += 1
            elif change_prop == "ChoiceParameters":
                if set_attr_property_element(props_el, "ChoiceParameters", build_choice_parameters_xml(get_child_indent(props_el), change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.ChoiceParameters")
                    modify_count += 1
            elif change_prop == "FillValue":
                if set_attr_property_element(props_el, "FillValue", build_fill_value_explicit_xml(get_attr_type_str_from_xml(props_el), change_value)):
                    info(f"Set {xml_tag} '{elem_name}'.FillValue")
                    modify_count += 1

            else:
                # Scalar property change (Indexing, FillChecking, Use, etc.)
                scalar_el = None
                for gc in props_el:
                    if localname(gc) == change_prop:
                        scalar_el = gc
                        break
                if scalar_el is not None:
                    value_str = get_child_prop_value(xml_tag, change_prop, change_value)
                    # Clear children and set text
                    for ch in list(scalar_el):
                        scalar_el.remove(ch)
                    scalar_el.text = value_str
                    info(f"Modified {xml_tag} '{elem_name}'.{change_prop} = {value_str}")
                    modify_count += 1
                else:
                    # create-if-missing: известное свойство создаём в позиции; неизвестное → ошибка (опечатка)
                    if change_prop not in known_child_props:
                        print(f"meta-edit: modify: неизвестное свойство '{change_prop}' у {xml_tag} '{elem_name}' (опечатка?)", file=sys.stderr)
                        sys.exit(1)
                    value_str = get_child_prop_value(xml_tag, change_prop, change_value)
                    new_nodes = import_fragment(f"<{change_prop}>{esc_xml_text(value_str)}</{change_prop}>")
                    if new_nodes:
                        insert_property_in_order(props_el, new_nodes[0], attr_prop_order, change_prop)
                        info(f"Created {xml_tag} '{elem_name}'.{change_prop} = {value_str}")
                        modify_count += 1


def process_modify(modify_def):
    for raw_key, value in modify_def.items():
        child_type = resolve_child_type_key(raw_key)

        if not child_type:
            die(f"Unknown modify child type: {raw_key}")

        if child_type == "properties":
            modify_properties(value)
        else:
            modify_child_elements(value, child_type)


# ============================================================
# Complex property helpers
# ============================================================

# Прощающий ввод MDObjectRef-путей: русские корни метаданных → английские + ссылочные формы
# ("CatalogRef.Валюты"/"СправочникСсылка.Валюты" → "Catalog.Валюты"). MDObjectRef ссылается на ОБЪЕКТ
# метаданных, а не на тип ссылки; вида метаданных, оканчивающегося на Ref, не существует → схлопывание
# однозначно. Виды на ЧЁТНЫХ позициях (0,2,4…), имена (нечётные) не трогаем. Канонические английские
# пути неизменны. Зеркало meta-compile.
md_ref_roots = {
    'справочник': 'Catalog', 'документ': 'Document', 'перечисление': 'Enum', 'константа': 'Constant',
    'регистрсведений': 'InformationRegister', 'регистрнакопления': 'AccumulationRegister',
    'регистрбухгалтерии': 'AccountingRegister', 'регистррасчета': 'CalculationRegister', 'регистррасчёта': 'CalculationRegister',
    'плансчетов': 'ChartOfAccounts', 'планвидовхарактеристик': 'ChartOfCharacteristicTypes',
    'планвидоврасчета': 'ChartOfCalculationTypes', 'планвидоврасчёта': 'ChartOfCalculationTypes',
    'планобмена': 'ExchangePlan', 'бизнеспроцесс': 'BusinessProcess', 'задача': 'Task',
    'журналдокументов': 'DocumentJournal', 'отчет': 'Report', 'отчёт': 'Report', 'обработка': 'DataProcessor',
    'табличнаячасть': 'TabularSection', 'реквизит': 'Attribute', 'измерение': 'Dimension', 'ресурс': 'Resource',
    'стандартныйреквизит': 'StandardAttribute', 'значениеперечисления': 'EnumValue', 'команда': 'Command',
    'признакучета': 'AccountingFlag', 'признакучёта': 'AccountingFlag',
    'catalogref': 'Catalog', 'documentref': 'Document', 'enumref': 'Enum',
    'chartofaccountsref': 'ChartOfAccounts', 'chartofcharacteristictypesref': 'ChartOfCharacteristicTypes',
    'chartofcalculationtypesref': 'ChartOfCalculationTypes', 'exchangeplanref': 'ExchangePlan',
    'businessprocessref': 'BusinessProcess', 'taskref': 'Task',
    'справочникссылка': 'Catalog', 'документссылка': 'Document', 'перечислениессылка': 'Enum',
    'плансчетовссылка': 'ChartOfAccounts', 'планвидовхарактеристикссылка': 'ChartOfCharacteristicTypes',
    'планвидоврасчетассылка': 'ChartOfCalculationTypes', 'планвидоврасчётассылка': 'ChartOfCalculationTypes',
    'планобменассылка': 'ExchangePlan', 'бизнеспроцессссылка': 'BusinessProcess', 'задачассылка': 'Task',
}


def normalize_md_object_ref(ref, default_root=None):
    """default_root — корень для ГОЛОГО имени без точки (owners: "Валюты" → "Catalog.Валюты")."""
    if not ref:
        return ref
    if '.' not in ref:
        return f'{default_root}.{ref}' if default_root else ref
    parts = ref.split('.')
    for k in range(0, len(parts), 2):
        t = md_ref_roots.get(parts[k].lower())
        if t:
            parts[k] = t
    return '.'.join(parts)


# mdref — значения списка суть MDObjectRef-пути → прогоняем через normalize_md_object_ref.
# root — корень для голого имени без точки.
# types — у каких объектов свойство есть (Properties выгрузок ERP, БП, УТ, УНФ).
# adopted — у каких заимствованных объектов расширение может менять свойство (8.3.27): прочие
# списки платформа либо контролирует на равенство основной конфигурации (Owners, RegisteredDocuments —
# расширение не применяется), либо молча выбрасывает при загрузке.
ref_object_types = ["Catalog", "Document", "ChartOfAccounts", "ChartOfCalculationTypes", "ChartOfCharacteristicTypes", "ExchangePlan", "BusinessProcess", "Task"]
complex_property_map = {
    "Owners": {"tag": "xr:Item", "attr": 'xsi:type="xr:MDObjectRef"', "mdref": True, "root": "Catalog", "types": ["Catalog"]},
    "RegisterRecords": {"tag": "xr:Item", "attr": 'xsi:type="xr:MDObjectRef"', "mdref": True, "types": ["Document", "Sequence"], "adopted": ["Document"]},
    "BasedOn": {"tag": "xr:Item", "attr": 'xsi:type="xr:MDObjectRef"', "mdref": True, "types": ref_object_types},
    "InputByString": {"tag": "xr:Field", "attr": None, "types": ref_object_types},
    "DataLockFields": {"tag": "xr:Field", "attr": None, "expand": True, "types": ref_object_types},
    "RegisteredDocuments": {"tag": "xr:Item", "attr": 'xsi:type="xr:MDObjectRef"', "mdref": True, "types": ["DocumentJournal"]},
}

# Известные свойства объекта (union по корпусу acc+erp 8.3.24) — allowlist для modify-property.
# Известное отсутствующее свойство create-if-missing создаётся; неизвестное (опечатка) → ошибка.
known_object_props = {
    'ActionPeriod', 'ActionPeriodUse', 'Addressing', 'AutoOrderByCode', 'Autonumbering', 'AuxiliaryChoiceForm',
    'AuxiliaryFolderChoiceForm', 'AuxiliaryFolderForm', 'AuxiliaryForm', 'AuxiliaryListForm', 'AuxiliaryObjectForm',
    'AuxiliaryRecordForm', 'AuxiliarySettingsForm', 'BaseCalculationTypes', 'BasePeriod', 'BasedOn',
    'CharacteristicExtValues', 'Characteristics', 'ChartOfAccounts', 'ChartOfCalculationTypes', 'CheckUnique',
    'ChoiceDataGetModeOnInputByString', 'ChoiceFoldersAndItems', 'ChoiceForm', 'ChoiceHistoryOnInput', 'ChoiceMode',
    'ChoiceParameterLinks', 'ChoiceParameters', 'CodeAllowedLength', 'CodeLength', 'CodeMask', 'CodeSeries', 'CodeType',
    'Comment', 'Correspondence', 'CreateOnInput', 'CreateTaskInPrivilegedMode', 'CurrentPerformer', 'DataHistory',
    'DataLockControlMode', 'DataLockFields', 'DefaultChoiceForm', 'DefaultFolderChoiceForm', 'DefaultFolderForm',
    'DefaultForm', 'DefaultListForm', 'DefaultObjectForm', 'DefaultPresentation', 'DefaultRecordForm', 'DefaultSettingsForm',
    'DefaultVariantForm', 'DependenceOnCalculationTypes', 'DescriptionLength', 'DistributedInfoBase', 'EditFormat',
    'EditType', 'EnableTotalsSliceFirst', 'EnableTotalsSliceLast', 'EnableTotalsSplitting',
    'ExecuteAfterWriteDataHistoryVersionProcessing', 'Explanation', 'ExtDimensionTypes', 'ExtendedEdit',
    'ExtendedListPresentation', 'ExtendedObjectPresentation', 'ExtendedPresentation', 'ExtendedRecordPresentation',
    'FillChecking', 'FoldersOnTop', 'Format', 'FullTextSearch', 'FullTextSearchOnInputByString', 'Hierarchical',
    'HierarchyType', 'IncludeConfigurationExtensions', 'IncludeHelpInContents', 'InformationRegisterPeriodicity',
    'InputByString', 'LevelCount', 'LimitLevelCount', 'LinkByType', 'ListPresentation', 'MainAddressingAttribute',
    'MainDataCompositionSchema', 'MainFilterOnPeriod', 'MarkNegatives', 'Mask', 'MaxExtDimensionCount', 'MaxValue',
    'MinValue', 'MultiLine', 'Name', 'NumberAllowedLength', 'NumberLength', 'NumberPeriodicity', 'NumberType', 'Numerator',
    'ObjectPresentation', 'OrderLength', 'Owners', 'PasswordMode', 'PeriodAdjustmentLength', 'Periodicity',
    'PostInPrivilegedMode', 'Posting', 'PredefinedDataUpdate', 'QuickChoice', 'RealTimePosting', 'RecordPresentation',
    'RegisterRecords', 'RegisterRecordsDeletion', 'RegisterRecordsWritingOnPost', 'RegisterType', 'RegisteredDocuments',
    'Schedule', 'ScheduleDate', 'ScheduleValue', 'SearchStringModeOnInputByString', 'SequenceFilling', 'SettingsStorage',
    'StandardAttributes', 'StandardTabularSections', 'SubordinationUse', 'Synonym', 'Task', 'TaskNumberAutoPrefix',
    'ToolTip', 'Type', 'UnpostInPrivilegedMode', 'UpdateDataHistoryImmediatelyAfterWrite', 'UseStandardCommands',
    'VariantsStorage', 'WriteMode',
}

# Известные свойства дочерних элементов (union Attribute/Dimension/Resource) — allowlist default-ветки modify-child.
# Ключи веток modify дочернего элемента в их написании. Стоят перед known_child_props: при канонизации
# первый выигрывает, и Name уходит в ветку переименования name, а не в скалярную.
child_modify_keys = [
    "add", "remove", "modify", "name", "type", "type+", "synonym", "Format", "EditFormat", "ToolTip", "ChoiceForm", "MinValue",
    "MaxValue", "LinkByType", "ChoiceParameterLinks", "ChoiceParameters", "FillValue",
]

# Свойства объекта типа LocalStringType (XSD MDClasses) — modify-property пишет их многоязычной строкой.
local_string_object_props = {
    'Synonym', 'ToolTip', 'Explanation', 'ObjectPresentation', 'ExtendedObjectPresentation', 'ListPresentation',
    'ExtendedListPresentation', 'RecordPresentation', 'ExtendedRecordPresentation', 'ExtendedPresentation',
    'Format', 'EditFormat',
}

known_child_props = {
    'AccountingFlag', 'Balance', 'BaseDimension', 'ChoiceFoldersAndItems', 'ChoiceForm', 'ChoiceHistoryOnInput',
    'ChoiceParameterLinks', 'ChoiceParameters', 'Comment', 'CreateOnInput', 'DataHistory', 'DenyIncompleteValues',
    'DocumentMap', 'EditFormat', 'ExtDimensionAccountingFlag', 'ExtendedEdit', 'FillChecking', 'FillFromFillingValue',
    'FillValue', 'Format', 'FullTextSearch', 'Indexing', 'LinkByType', 'MainFilter', 'MarkNegatives', 'Mask', 'Master',
    'MaxValue', 'MinValue', 'MultiLine', 'Name', 'PasswordMode', 'QuickChoice', 'RegisterRecordsMap', 'ScheduleLink',
    'Synonym', 'ToolTip', 'Type', 'Use', 'UseInTotals',
}

# Канонический порядок свойств реквизита (последовательность build_attribute_fragment) — для вставки в позицию.
attr_prop_order = [
    'Name', 'Synonym', 'Comment', 'Type', 'PasswordMode', 'Format', 'EditFormat', 'ToolTip', 'MarkNegatives', 'Mask',
    'MultiLine', 'ExtendedEdit', 'MinValue', 'MaxValue', 'FillFromFillingValue', 'FillValue', 'FillChecking',
    'ChoiceFoldersAndItems', 'ChoiceParameterLinks', 'ChoiceParameters', 'QuickChoice', 'CreateOnInput', 'ChoiceForm',
    'LinkByType', 'ChoiceHistoryOnInput', 'Use', 'Indexing', 'FullTextSearch', 'DataHistory',
]


def insert_property_in_order(props_el, new_node, order_array, prop_name):
    """Вставить новое свойство в Properties в канонической позиции (по order_array); иначе append."""
    child_indent = get_child_indent(props_el)
    ref_node = None
    idx = order_array.index(prop_name) if (order_array and prop_name in order_array) else -1
    if idx >= 0:
        for ch in props_el:
            cl = localname(ch)
            if cl in order_array and order_array.index(cl) > idx:
                ref_node = ch
                break
    insert_before_element(props_el, new_node, ref_node, child_indent)


def set_attr_property_element(props_el, prop_name, fragment_xml):
    """Заменить существующий элемент свойства реквизита новым фрагментом, либо создать в позиции."""
    new_nodes = import_fragment(fragment_xml)
    if not new_nodes:
        return False
    existing = None
    for ch in props_el:
        if localname(ch) == prop_name:
            existing = ch
            break
    if existing is not None:
        idx = list(props_el).index(existing)
        new_nodes[0].tail = existing.tail
        props_el.insert(idx + 1, new_nodes[0])
        remove_node_with_whitespace(existing)
    else:
        insert_property_in_order(props_el, new_nodes[0], attr_prop_order, prop_name)
    return True


def build_min_max_value_xml(tag, val):
    """MinValue/MaxValue — типизированное значение (порт Emit-MinMaxValue): nil / xs:string / xs:decimal."""
    if val is None or str(val) == '':
        return f'<{tag} xsi:nil="true"/>'
    t = 'xs:string' if isinstance(val, str) else 'xs:decimal'
    return f'<{tag} xsi:type="{t}">{esc_xml_text(str(val))}</{tag}>'


# --- Порт из meta-compile: развёртка путей данных + связи выбора / тип по ссылке (structural modify) ---

def get_ch_el_prop(obj, names):
    """Свойство из dict по списку синонимов (первый найденный, иначе None)."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        for n in names:
            if n in obj:
                return obj[n]
    return None


# Пары EN↔RU стандартных реквизитов Catalog/Document (для resolve_std_attr_en; py-карты плоские, восстанавливаем).
_STD_ATTR_BY_CTX = {
    'Catalog': [('Ref', 'Ссылка'), ('DeletionMark', 'ПометкаУдаления'), ('Predefined', 'Предопределенный'),
                ('PredefinedDataName', 'ИмяПредопределенныхДанных'), ('Code', 'Код'), ('Description', 'Наименование'),
                ('Owner', 'Владелец'), ('Parent', 'Родитель'), ('IsFolder', 'ЭтоГруппа')],
    'Document': [('Ref', 'Ссылка'), ('DeletionMark', 'ПометкаУдаления'), ('Date', 'Дата'),
                 ('Number', 'Номер'), ('Posted', 'Проведен')],
}


def resolve_std_attr_en(name):
    """Стандартный реквизит рус/англ → английский (Catalog/Document)."""
    pairs = _STD_ATTR_BY_CTX.get(obj_type)
    if not pairs:
        return None
    nl = str(name).lower()
    for en, ru in pairs:
        if nl == en.lower() or nl == ru.lower():
            return en
    return None


def expand_data_path(dp):
    """Прощающий ввод пути данных: короткое имя реквизита → полный путь объекта (порт Expand-DataPath)."""
    if not dp:
        return dp
    s = str(dp)
    if re.search(r'[:/]', s):
        return s
    if re.match(r'^-?\d+$', s):
        return s
    if re.match(r'^(StandardAttribute|Attribute)\.', s):
        return f"{obj_type}.{obj_name}.{s}"
    if '.' not in s:
        en = resolve_std_attr_en(s)
        if en:
            return f"{obj_type}.{obj_name}.StandardAttribute.{en}"
        return f"{obj_type}.{obj_name}.Attribute.{s}"
    return s


def convert_from_ch_link_shorthand(s):
    """Shorthand "name=path" | "name=path:Clear|DontChange" → {name, dataPath, valueChange?}."""
    eq = s.find('=')
    if eq < 0:
        return {'name': s.strip()}
    o = {'name': s[:eq].strip()}
    rest = s[eq + 1:].strip()
    m = re.match(r'^(.*):(Clear|DontChange|очистить|неизменять)$', rest, re.IGNORECASE)
    if m:
        o['dataPath'] = m.group(1).strip()
        o['valueChange'] = m.group(2)
    else:
        o['dataPath'] = rest
    return o


def build_link_by_type_xml(indent, spec):
    """LinkByType — {dataPath, linkItem?} (порт Emit-LinkByType)."""
    if not spec:
        return f"{indent}<LinkByType/>"
    if isinstance(spec, str):
        dp = spec
        li = 0
    else:
        dp = str(get_ch_el_prop(spec, ['dataPath', 'path', 'путь']) or '')
        li_raw = get_ch_el_prop(spec, ['linkItem', 'элементСвязи'])
        li = li_raw if li_raw is not None else 0
    if not dp:
        return f"{indent}<LinkByType/>"
    dp = expand_data_path(dp)
    return "\r\n".join([
        f"{indent}<LinkByType>",
        f"{indent}\t<xr:DataPath>{esc_xml_text(str(dp))}</xr:DataPath>",
        f"{indent}\t<xr:LinkItem>{li}</xr:LinkItem>",
        f"{indent}</LinkByType>",
    ])


def build_choice_parameter_links_xml(indent, cpl):
    """ChoiceParameterLinks — [{name, dataPath, valueChange?}] (порт Emit-ChoiceParameterLinks)."""
    items = cpl if isinstance(cpl, list) else ([cpl] if cpl else [])
    if not items:
        return f"{indent}<ChoiceParameterLinks/>"
    parts = [f"{indent}<ChoiceParameterLinks>"]
    for lk in items:
        if isinstance(lk, str):
            lk = convert_from_ch_link_shorthand(lk)
        name = get_ch_el_prop(lk, ['name', 'имя'])
        dp = expand_data_path(get_ch_el_prop(lk, ['dataPath', 'path', 'путь']))
        vc_raw = get_ch_el_prop(lk, ['valueChange', 'режимИзменения'])
        vc = 'Clear'
        if vc_raw:
            low = str(vc_raw).lower()
            if re.match(r'^(clear|очистить|очистка)$', low):
                vc = 'Clear'
            elif re.match(r'^(dontchange|неизменять|неменять|нет)$', low):
                vc = 'DontChange'
            else:
                vc = normalize_enum_value('ValueChange', str(vc_raw))
        parts.append(f"{indent}\t<xr:Link>")
        parts.append(f"{indent}\t\t<xr:Name>{esc_xml_text(str(name) if name is not None else '')}</xr:Name>")
        parts.append(f'{indent}\t\t<xr:DataPath xsi:type="xs:string">{esc_xml_text(str(dp) if dp is not None else "")}</xr:DataPath>')
        parts.append(f"{indent}\t\t<xr:ValueChange>{vc}</xr:ValueChange>")
        parts.append(f"{indent}\t</xr:Link>")
    parts.append(f"{indent}</ChoiceParameterLinks>")
    return "\r\n".join(parts)


# --- Порт из meta-compile: значения параметров выбора (ChoiceParameters) ---

fill_ref_roots = {
    'перечисление': 'Enum', 'справочник': 'Catalog', 'документ': 'Document',
    'плансчетов': 'ChartOfAccounts', 'планвидовхарактеристик': 'ChartOfCharacteristicTypes',
    'планвидоврасчета': 'ChartOfCalculationTypes', 'планвидоврасчёта': 'ChartOfCalculationTypes',
    'планобмена': 'ExchangePlan', 'бизнеспроцесс': 'BusinessProcess', 'задача': 'Task',
    'enum': 'Enum', 'catalog': 'Catalog', 'document': 'Document', 'chartofaccounts': 'ChartOfAccounts',
    'chartofcharacteristictypes': 'ChartOfCharacteristicTypes', 'chartofcalculationtypes': 'ChartOfCalculationTypes',
    'exchangeplan': 'ExchangePlan', 'businessprocess': 'BusinessProcess', 'task': 'Task',
}
fill_empty_ref_words = {'emptyref', 'пустаяссылка'}
fill_enum_val_words = {'enumvalue', 'значениеперечисления'}
account_type_values = ('Active', 'Passive', 'ActivePassive')
fill_ref_kind_root = {
    'catalogref': 'Catalog', 'documentref': 'Document', 'enumref': 'Enum',
    'chartofaccountsref': 'ChartOfAccounts', 'chartofcharacteristictypesref': 'ChartOfCharacteristicTypes',
    'chartofcalculationtypesref': 'ChartOfCalculationTypes', 'exchangeplanref': 'ExchangePlan',
    'businessprocessref': 'BusinessProcess', 'taskref': 'Task',
}


def convert_to_ch_scalar(s):
    t = str(s).strip()
    if re.match(r'^(true|истина)$', t, re.IGNORECASE):
        return True
    if re.match(r'^(false|ложь)$', t, re.IGNORECASE):
        return False
    if re.match(r'^-?\d+$', t):
        return int(t)
    if re.match(r'^-?\d+\.\d+$', t):
        return float(t)
    return t


def format_fill_num(n):
    if isinstance(n, float):
        return str(int(n)) if n == int(n) else repr(n)
    return str(n)


def normalize_fill_ref(s):
    if not s:
        return None
    if re.match(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\.[0-9a-fA-F-]+$', s):
        return s
    parts = s.split('.')
    if len(parts) < 2:
        return None
    root = fill_ref_roots.get(parts[0].lower())
    if not root:
        return None
    type_name = parts[1]
    if root == 'Enum':
        if len(parts) == 2:
            return None
        if len(parts) == 3:
            if parts[2].lower() in fill_empty_ref_words:
                return f"Enum.{type_name}.EmptyRef"
            return f"Enum.{type_name}.EnumValue.{parts[2]}"
        member = parts[2]
        rest = '.'.join(parts[3:]) if member.lower() in fill_enum_val_words else '.'.join(parts[2:])
        return f"Enum.{type_name}.EnumValue.{rest}"
    tail = list(parts[1:])
    for i in range(len(tail)):
        if tail[i].lower() in fill_empty_ref_words:
            tail[i] = 'EmptyRef'
    return f"{root}." + '.'.join(tail)


def expand_choice_ref_value(value, type_str):
    if not type_str:
        return None
    t = resolve_type_str(type_str)
    root = None
    tn = None
    m = re.match(r'^(\w+Ref)\.(.+)$', t)
    if m:
        root = fill_ref_kind_root.get(m.group(1).lower())
        tn = m.group(2)
    else:
        m2 = re.match(r'^([^.]+)\.(.+)$', t)
        if m2:
            root = fill_ref_roots.get(m2.group(1).lower())
            tn = m2.group(2)
    if not root:
        return None
    if str(value).lower() in fill_empty_ref_words:
        return f"{root}.{tn}.EmptyRef"
    if root == 'Enum':
        return f"Enum.{tn}.EnumValue.{value}"
    return f"{root}.{tn}.{value}"


def normalize_choice_value(value):
    if isinstance(value, bool):
        return {'XsiType': 'xs:boolean', 'Text': 'true' if value else 'false'}
    if isinstance(value, (int, float)):
        return {'XsiType': 'xs:decimal', 'Text': format_fill_num(value)}
    s = str(value)
    if s == '':
        return {'XsiType': 'xs:string', 'Text': ''}
    if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$', s):
        return {'XsiType': 'xs:dateTime', 'Text': s}
    ref = normalize_fill_ref(s)
    if ref:
        return {'XsiType': 'xr:DesignTimeRef', 'Text': ref}
    if s in account_type_values:
        return {'XsiType': 'ent:AccountType', 'Text': s}
    return {'XsiType': 'xs:string', 'Text': s}


def normalize_choice_value_t(value, type_str):
    if type_str and isinstance(value, str) and '.' not in str(value):
        ex = expand_choice_ref_value(value, type_str)
        if ex:
            return {'XsiType': 'xr:DesignTimeRef', 'Text': ex}
    return normalize_choice_value(value)


def convert_from_ch_param_shorthand(s):
    eq = s.find('=')
    if eq < 0:
        return {'name': s.strip()}
    name = s[:eq].strip()
    rest = s[eq + 1:]
    if ',' in rest:
        return {'name': name, 'value': [convert_to_ch_scalar(p) for p in rest.split(',')]}
    return {'name': name, 'value': convert_to_ch_scalar(rest)}


def build_choice_parameters_xml(indent, cp):
    """ChoiceParameters — [{name, type?, value?}] (порт Emit-ChoiceParameters). Требует xmlns:app в import_fragment."""
    items = cp if isinstance(cp, list) else ([cp] if cp else [])
    if not items:
        return f"{indent}<ChoiceParameters/>"
    parts = [f"{indent}<ChoiceParameters>"]
    for item in items:
        if isinstance(item, str):
            item = convert_from_ch_param_shorthand(item)
        name = get_ch_el_prop(item, ['name', 'имя'])
        ptype = get_ch_el_prop(item, ['type', 'тип'])
        has_val = False
        val = None
        if isinstance(item, dict):
            if 'value' in item:
                has_val = True
                val = item['value']
            elif 'значение' in item:
                has_val = True
                val = item['значение']
        val_is_array = isinstance(val, list)
        parts.append(f'{indent}\t<app:item name="{esc_xml(str(name) if name is not None else "")}">')
        if not has_val:
            parts.append(f'{indent}\t\t<app:value xsi:nil="true"/>')
        elif val_is_array:
            parts.append(f'{indent}\t\t<app:value xsi:type="v8:FixedArray">')
            for v in val:
                norm = normalize_choice_value_t(v, ptype)
                if not norm['Text']:
                    parts.append(f'{indent}\t\t\t<v8:Value xsi:type="{norm["XsiType"]}"/>')
                else:
                    parts.append(f'{indent}\t\t\t<v8:Value xsi:type="{norm["XsiType"]}">{esc_xml_text(norm["Text"])}</v8:Value>')
            parts.append(f'{indent}\t\t</app:value>')
        else:
            norm = normalize_choice_value_t(val, ptype)
            if not norm['Text']:
                parts.append(f'{indent}\t\t<app:value xsi:type="{norm["XsiType"]}"/>')
            else:
                parts.append(f'{indent}\t\t<app:value xsi:type="{norm["XsiType"]}">{esc_xml_text(norm["Text"])}</app:value>')
        parts.append(f'{indent}\t</app:item>')
    parts.append(f"{indent}</ChoiceParameters>")
    return "\r\n".join(parts)


# --- Порт из meta-compile: явное значение заполнения (FillValue) ---

fill_bool_true = {'true', 'истина', 'да'}
fill_bool_false = {'false', 'ложь', 'нет'}


def esc_xml_text(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def get_fill_type_category(type_str):
    if not type_str:
        return 'String'          # реквизит без типа → неквалифиц. строка
    if '+' in type_str:
        return 'Other'           # составной тип → nil-дефолт
    t = resolve_type_str(type_str)
    if re.match(r'^Boolean$', t):
        return 'Boolean'
    prim = parse_primitive_type(t, 10, 0, 10)
    if prim and not prim.get('error'):
        if prim['kind'] != 'Date':
            return prim['kind']
        if prim['fractions'] != 'Time':
            return 'Date'
    return 'Other'               # ссылки, TypeSet, ValueStorage, … → nil-дефолт


def expand_fill_short_ref(s, type_str):
    if not type_str or '+' in type_str:
        return None
    t = resolve_type_str(type_str)
    m = re.match(r'^(\w+Ref)\.(.+)$', t)
    if not m:
        return None
    root = fill_ref_kind_root.get(m.group(1).lower())
    if not root:
        return None
    type_name = m.group(2)
    if s.lower() in fill_empty_ref_words:
        return f"{root}.{type_name}.EmptyRef"
    if root == 'Enum':
        return f"Enum.{type_name}.EnumValue.{s}"
    return f"{root}.{type_name}.{s}"


def resolve_fill_value_spec(s, type_str):
    cat = get_fill_type_category(type_str)
    if s == '':
        return {'XsiType': 'xs:string', 'Text': ''}
    if cat == 'String':
        return {'XsiType': 'xs:string', 'Text': s}
    if cat == 'Boolean' or s.lower() in fill_bool_true or s.lower() in fill_bool_false:
        if s.lower() in fill_bool_true:
            return {'XsiType': 'xs:boolean', 'Text': 'true'}
        if s.lower() in fill_bool_false:
            return {'XsiType': 'xs:boolean', 'Text': 'false'}
    if cat == 'Number':
        return {'XsiType': 'xs:decimal', 'Text': s}
    if cat == 'Date' or re.match(r'^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2})?$', s):
        if re.match(r'^\d{4}-\d{2}-\d{2}$', s):
            s = s + 'T00:00:00'
        return {'XsiType': 'xs:dateTime', 'Text': s}
    ref = normalize_fill_ref(s)
    if ref:
        return {'XsiType': 'xr:DesignTimeRef', 'Text': ref}
    short = expand_fill_short_ref(s, type_str)
    if short:
        return {'XsiType': 'xr:DesignTimeRef', 'Text': short}
    return {'XsiType': 'xs:string', 'Text': s}


def get_attr_type_str_from_xml(props_el):
    """Извлечь тип реквизита из XML (<Type>/<v8:Type>) → DSL-typeStr для категоризации FillValue."""
    type_el = None
    for ch in props_el:
        if localname(ch) == 'Type':
            type_el = ch
            break
    if type_el is None:
        return ""
    mapped = []
    for ch in type_el:
        if localname(ch) == 'Type':
            t = (ch.text or '').strip()
            colon = t.find(':')
            if colon >= 0:
                t = t[colon + 1:]
            if t == 'string':
                mapped.append('String')
            elif t == 'decimal':
                mapped.append('Number')
            elif t == 'boolean':
                mapped.append('Boolean')
            elif t == 'dateTime':
                mapped.append('Date')
            else:
                mapped.append(t)
    if not mapped:
        return ""
    if len(mapped) > 1:
        return ' + '.join(mapped)
    return mapped[0]


def build_fill_value_explicit_xml(type_str, spec):
    """FillValue — явное значение (порт Emit-FillValue, ветка hasSpec)."""
    if spec is None:
        return '<FillValue xsi:nil="true"/>'
    if isinstance(spec, bool):
        return f'<FillValue xsi:type="xs:boolean">{"true" if spec else "false"}</FillValue>'
    if isinstance(spec, (int, float)):
        return f'<FillValue xsi:type="xs:decimal">{format_fill_num(spec)}</FillValue>'
    if to_dsl_bool(get_ch_el_prop(spec, ['nil']), 'nil', False):
        return '<FillValue xsi:nil="true"/>'
    if to_dsl_bool(get_ch_el_prop(spec, ['emptyRef', 'пустаяссылка']), 'emptyRef', False):
        return '<FillValue xsi:type="xr:DesignTimeRef"/>'
    r = resolve_fill_value_spec(str(spec), type_str)
    if r['Text'] == '' and r['XsiType'] == 'xs:string':
        return '<FillValue xsi:type="xs:string"/>'
    return f'<FillValue xsi:type="{r["XsiType"]}">{esc_xml_text(r["Text"])}</FillValue>'


# Прощающий ввод: ключ свойства в любом регистре сводим к каноническому имени из списка (первое
# совпадение без учёта регистра). Дальше работаем только с ним — в XML уходит имя тега, а не
# написание из входа. Неизвестное возвращается как есть — его отвергнет allowlist.
def canonical_name(name, canon):
    low = name.lower()
    for c in canon:
        if c.lower() == low:
            return c
    return name


def find_property_element(prop_name):
    for child in properties_el:
        if localname(child) == prop_name:
            return child
    return None


# Объект заимствован в расширение.
def object_is_adopted():
    bel = find_property_element('ObjectBelonging')
    return bool(bel is not None and (bel.text or '').strip() == 'Adopted')


# Для заимствованного объекта с собственными предопределёнными платформа требует
# PropertyState Predefined=Extended в InternalInfo (формат 2.19+).
def ensure_predefined_property_state():
    ii = None
    for ch in obj_element:
        if localname(ch) == 'InternalInfo':
            ii = ch
            break
    obj_indent = get_child_indent(obj_element)
    ii_indent = obj_indent + '\t'
    if ii is None:
        frag = (f"{obj_indent}<InternalInfo>\r\n"
                f"{ii_indent}<xr:PropertyState>\r\n"
                f"{ii_indent}\t<xr:Property>Predefined</xr:Property>\r\n"
                f"{ii_indent}\t<xr:State>Extended</xr:State>\r\n"
                f"{ii_indent}</xr:PropertyState>\r\n"
                f"{obj_indent}</InternalInfo>")
        nodes = import_fragment(frag)
        insert_before_element(obj_element, nodes[0], properties_el, obj_indent)
        return

    existing = None
    first_state = None
    for ch in ii:
        if localname(ch) != 'PropertyState':
            continue
        if first_state is None:
            first_state = ch
        pn = next(((gc.text or '').strip() for gc in ch if localname(gc) == 'Property'), None)
        if pn == 'Predefined':
            existing = ch
            break
    if existing is not None:
        state = next((gc for gc in existing if localname(gc) == 'State'), None)
        if state is not None:
            state.text = 'Extended'
        else:
            st_indent = get_child_indent(existing)
            nodes = import_fragment(f"{st_indent}<xr:State>Extended</xr:State>")
            insert_before_element(existing, nodes[0], None, st_indent)
        return

    frag = (f"{ii_indent}<xr:PropertyState>\r\n"
            f"{ii_indent}\t<xr:Property>Predefined</xr:Property>\r\n"
            f"{ii_indent}\t<xr:State>Extended</xr:State>\r\n"
            f"{ii_indent}</xr:PropertyState>")
    nodes = import_fragment(frag)
    insert_before_element(ii, nodes[0], first_state, ii_indent)


# --- Расширение типа (type+=) -------------------------------------------------------------


def test_props_adopted(props_el):
    for ch in props_el:
        if isinstance(ch.tag, str) and localname(ch) == "ObjectBelonging":
            return (ch.text or "").strip() == "Adopted"
    return False


def xml_sig(node):
    if not isinstance(node.tag, str):
        return (node.text or "").strip() if node.text else ""
    ln = localname(node)
    parts = [ln]
    txt = (node.text or "").strip()
    if txt:
        if ln in ("Type", "TypeSet"):
            txt = re.sub(r"^(?!xs:|v8:)[A-Za-z_][\w.-]*:", "cfg:", txt)
        parts.append(txt)
    for ch in node:
        if isinstance(ch.tag, str):
            parts.append(xml_sig(ch))
    return "(".join(parts) + ")"


def get_type_component_sigs_from_nodes(nodes):
    comps = []
    cur = None
    for n in nodes:
        if not isinstance(n.tag, str):
            continue
        ln = localname(n)
        if ln in ("Type", "TypeSet"):
            if cur is not None:
                comps.append(cur)
            cur = xml_sig(n)
        elif ln.endswith("Qualifiers") and cur is not None:
            cur = cur + "|" + xml_sig(n)
    if cur is not None:
        comps.append(cur)
    return comps


def get_type_part_nodes(part, indent):
    inner = build_type_content_xml(indent, part)
    if not inner:
        return []
    return import_fragment(inner)


def get_type_part_sig(part):
    nodes = get_type_part_nodes(part, "")
    sigs = get_type_component_sigs_from_nodes(nodes)
    return "|".join(sigs)


def split_type_add_value(value):
    if value is None:
        return []
    parts = []
    if isinstance(value, (list, tuple)):
        raw = []
        for v in value:
            raw.extend(re.split(r"\s*\+\s*", str(v)))
    else:
        raw = re.split(r"\s*\+\s*", str(value))
    for p in raw:
        p = p.strip()
        if p:
            parts.append(p)
    return parts


def get_new_type_parts(parts, existing_sigs, label, allow_existing_base=False):
    seen = list(existing_sigs or [])
    existing_base = []
    for s in seen:
        bk = s.split("|", 1)[0]
        if bk not in existing_base:
            existing_base.append(bk)
    new_base = []
    result = []
    for p in parts:
        sig = get_type_part_sig(p)
        if sig in seen:
            warn(f"Type '{p}' is already present in {label}, skipping")
            continue
        bk = sig.split("|", 1)[0]
        if not allow_existing_base and bk in existing_base:
            die(f"Type '{p}': base type is already present in {label} with different qualifiers — a TypeDescription allows one qualifier set per base type")
        if bk in new_base:
            die(f"Type '{p}': base type is listed twice in type+ for {label} with different qualifiers — specify it once")
        seen.append(sig)
        new_base.append(bk)
        result.append(p)
    return result


def ensure_type_multi_state(owner_element):
    if format_rank < 219:
        die(f"Borrowed type extension requires format 2.19+ (file is {format_version})")
    ii = None
    for ch in owner_element:
        if isinstance(ch.tag, str) and localname(ch) == "InternalInfo":
            ii = ch
            break
    owner_indent = get_child_indent(owner_element)
    if ii is None:
        ii_indent = owner_indent
        frag = (f"{ii_indent}<InternalInfo>\r\n"
                f"{ii_indent}\t<xr:PropertyState>\r\n"
                f"{ii_indent}\t\t<xr:Property>Type</xr:Property>\r\n"
                f"{ii_indent}\t\t<xr:State>MultiState</xr:State>\r\n"
                f"{ii_indent}\t</xr:PropertyState>\r\n"
                f"{ii_indent}</InternalInfo>")
        nodes = import_fragment(frag)
        props_ref = next((ch for ch in owner_element if isinstance(ch.tag, str) and localname(ch) == "Properties"), None)
        insert_before_element(owner_element, nodes[0], props_ref, ii_indent)
        return
    existing = None
    for ch in ii:
        if not isinstance(ch.tag, str) or localname(ch) != "PropertyState":
            continue
        pn = next(((gc.text or "").strip() for gc in ch if isinstance(gc.tag, str) and localname(gc) == "Property"), None)
        if pn == "Type":
            existing = ch
            break
    if existing is not None:
        state = next((gc for gc in existing if isinstance(gc.tag, str) and localname(gc) == "State"), None)
        if state is not None:
            old_state = (state.text or "").strip()
            if old_state != "MultiState":
                warn(f"PropertyState Type was '{old_state}' — changed to MultiState for type extension; review xr:CheckValue/xr:NotifyValue parts")
            state.text = "MultiState"
        else:
            st_indent = get_child_indent(existing)
            nodes = import_fragment(f"{st_indent}<xr:State>MultiState</xr:State>")
            insert_before_element(existing, nodes[0], None, st_indent)
        return
    has_elements = any(isinstance(ch.tag, str) for ch in ii)
    ii_indent = get_child_indent(ii) if has_elements else f"{owner_indent}\t"
    frag = (f"{ii_indent}<xr:PropertyState>\r\n"
            f"{ii_indent}\t<xr:Property>Type</xr:Property>\r\n"
            f"{ii_indent}\t<xr:State>MultiState</xr:State>\r\n"
            f"{ii_indent}</xr:PropertyState>")
    nodes = import_fragment(frag)
    insert_before_element(ii, nodes[0], None, ii_indent)


def test_extension_root_dir(dir_):
    cfg = os.path.join(dir_, "Configuration.xml")
    if not os.path.isfile(cfg):
        return False
    try:
        doc_root = etree.parse(cfg).getroot()
    except Exception:
        return False
    cfg_el = next((ch for ch in doc_root if isinstance(ch.tag, str) and localname(ch) == "Configuration"), None)
    if cfg_el is None:
        return False
    for ch in cfg_el:
        if not isinstance(ch.tag, str) or localname(ch) != "Properties":
            continue
        for p in ch:
            if isinstance(p.tag, str) and localname(p) in ("ObjectBelonging", "ConfigurationExtensionPurpose"):
                return True
    return False


def get_extension_root(path):
    d = os.path.dirname(os.path.abspath(path))
    for _ in range(12):
        if not d:
            break
        if test_extension_root_dir(d):
            return d
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


def show_missing_ref_type_hints(parts):
    root = get_extension_root(resolved_path)
    if not root:
        return
    ref_map = {
        "CatalogRef": ("Catalog", "Catalogs"), "DocumentRef": ("Document", "Documents"),
        "EnumRef": ("Enum", "Enums"), "ChartOfAccountsRef": ("ChartOfAccounts", "ChartsOfAccounts"),
        "ChartOfCharacteristicTypesRef": ("ChartOfCharacteristicTypes", "ChartsOfCharacteristicTypes"),
        "ChartOfCalculationTypesRef": ("ChartOfCalculationTypes", "ChartsOfCalculationTypes"),
        "ExchangePlanRef": ("ExchangePlan", "ExchangePlans"),
        "BusinessProcessRef": ("BusinessProcess", "BusinessProcesses"),
        "BusinessProcessRoutePointRef": ("BusinessProcess", "BusinessProcesses"),
        "TaskRef": ("Task", "Tasks"), "DefinedType": ("DefinedType", "DefinedTypes"),
        "Characteristic": ("ChartOfCharacteristicTypes", "ChartsOfCharacteristicTypes"),
    }
    seen = set()
    re_ref = re.compile(r"<v8:(?:Type|TypeSet)\b[^>]*>(?:\w+:)?([A-Za-z]+)\.([^<\s]+)</v8:(?:Type|TypeSet)>")
    for p in parts:
        inner = build_type_content_xml("", p)
        if not inner:
            continue
        for m in re_ref.finditer(inner):
            kind_ref, name = m.group(1), m.group(2)
            if kind_ref not in ref_map:
                continue
            kind, dir_ = ref_map[kind_ref]
            key = f"{kind}.{name}"
            if key in seen:
                continue
            seen.add(key)
            file_ = os.path.join(root, dir_, f"{name}.xml")
            if not os.path.isfile(file_):
                warn(f"Type {kind_ref}.{name} requires {key} in the extension — borrow it: cfe-borrow -Object {key} -ConfigPath <source config>")


def add_type_to_target(owner_element, props_el, value, is_adopted, label):
    parts = split_type_add_value(value)
    if not parts:
        die(f"type+: no types specified for {label}")
    type_el = next((ch for ch in props_el if isinstance(ch.tag, str) and localname(ch) == "Type"), None)
    type_indent = get_child_indent(props_el)

    if not is_adopted:
        existing_sigs = get_type_component_sigs_from_nodes(list(type_el)) if type_el is not None else []
        to_add = get_new_type_parts(parts, existing_sigs, label)
        if not to_add:
            return False
        if type_el is None:
            new_nodes = import_fragment(build_value_type_xml(type_indent, " + ".join(to_add)))
            if new_nodes:
                insert_property_in_order(props_el, new_nodes[0], attr_prop_order, "Type")
        else:
            has_children = any(isinstance(ch.tag, str) for ch in type_el)
            child_indent = get_child_indent(type_el) if has_children else f"{type_indent}\t"
            for p in to_add:
                for node in get_type_part_nodes(p, child_indent):
                    insert_before_element(type_el, node, None, child_indent)
        info(f"Added type(s) to {label}: {', '.join(to_add)}")
        show_missing_ref_type_hints(to_add)
        return True

    xsi_ns = "{http://www.w3.org/2001/XMLSchema-instance}type"
    is_extended = type_el is not None and "ExtendedProperty" in (type_el.get(xsi_ns) or "")
    if is_extended:
        extend_el = next((ch for ch in type_el if isinstance(ch.tag, str) and localname(ch) == "ExtendValue"), None)
        existing_sigs = get_type_component_sigs_from_nodes(list(extend_el)) if extend_el is not None else []
        to_add = get_new_type_parts(parts, existing_sigs, label)
        if not to_add:
            return False
        if extend_el is not None:
            has_children = any(isinstance(ch.tag, str) for ch in extend_el)
            ev_child_indent = get_child_indent(extend_el) if has_children else f"{type_indent}\t\t"
            for p in to_add:
                for node in get_type_part_nodes(p, ev_child_indent):
                    insert_before_element(extend_el, node, None, ev_child_indent)
        else:
            has_type_children = any(isinstance(ch.tag, str) for ch in type_el)
            ev_indent = get_child_indent(type_el) if has_type_children else f"{type_indent}\t"
            inner_indent = f"{ev_indent}\t"
            inner_lines = [build_type_content_xml(inner_indent, p) for p in to_add]
            frag = (f'{ev_indent}<xr:ExtendValue xsi:type="v8:TypeDescription">\r\n'
                    + "\r\n".join(inner_lines)
                    + f"\r\n{ev_indent}</xr:ExtendValue>")
            ev_nodes = import_fragment(frag)
            ref = next((ch for ch in type_el if isinstance(ch.tag, str) and localname(ch) == "NotifyValue"), None)
            insert_before_element(type_el, ev_nodes[0], ref, ev_indent)
    else:
        existing_sigs = get_type_component_sigs_from_nodes(list(type_el)) if type_el is not None else []
        to_add = get_new_type_parts(parts, existing_sigs, label, allow_existing_base=True)
        if not to_add:
            return False
        inner_indent = f"{type_indent}\t\t"
        inner_lines = [build_type_content_xml(inner_indent, p) for p in to_add]
        frag = (f'{type_indent}<Type xsi:type="xr:ExtendedProperty">\r\n'
                f'{type_indent}\t<xr:ExtendValue xsi:type="v8:TypeDescription">\r\n'
                + "\r\n".join(inner_lines)
                + f"\r\n{type_indent}\t</xr:ExtendValue>\r\n{type_indent}</Type>")
        nodes = import_fragment(frag)
        if type_el is not None:
            type_idx = list(props_el).index(type_el)
            nodes[0].tail = type_el.tail
            props_el.insert(type_idx, nodes[0])
            props_el.remove(type_el)
        else:
            insert_property_in_order(props_el, nodes[0], attr_prop_order, "Type")
    ensure_type_multi_state(owner_element)
    info(f"Extended type of {label}: +{', '.join(to_add)}")
    show_missing_ref_type_hints(to_add)
    return True


# Элемент свойства-списка. Свойство, которого у типа объекта нет, — ошибка (раньше на справочнике
# add-registerRecord тихо не делал ничего). У заимствованного объекта расширения в Properties только
# изменённые свойства, поэтому отсутствующий элемент при create создаём (в конец, как modify_properties);
# у обычного объекта выгрузка содержит все свойства, и отсутствие элемента — ошибка.
def get_list_property_element(prop_name, create):
    map_entry = complex_property_map.get(prop_name)
    if map_entry and obj_type not in map_entry["types"]:
        die(f"Свойство '{prop_name}' не применимо к {obj_type}")
    belonging = find_property_element("ObjectBelonging")
    is_adopted = belonging is not None and (belonging.text or "") == "Adopted"
    if is_adopted and obj_type not in (map_entry or {}).get("adopted", []):
        die(f"Свойство '{prop_name}' заимствованного объекта {obj_type}.{obj_name} расширение не меняет — значение берётся из основной конфигурации")
    prop_el = find_property_element(prop_name)
    if prop_el is not None:
        return prop_el
    if not is_adopted:
        die(f"В Properties объекта {obj_type}.{obj_name} нет элемента '{prop_name}' — файл не из выгрузки платформы?")
    if not create:
        return None
    new_nodes = import_fragment(f"<{prop_name}/>")
    insert_property_in_order(properties_el, new_nodes[0], None, prop_name)
    return new_nodes[0]


def get_complex_property_values(prop_el):
    values = []
    for child in prop_el:
        values.append((child.text or "").strip())
    return values


def add_complex_property_item(property_name, values):
    global add_count

    map_entry = complex_property_map.get(property_name)
    if not map_entry:
        die(f"Unknown complex property: {property_name}")
    if map_entry.get("expand"):
        values = [expand_data_path(str(v)) for v in values]
    if map_entry.get("mdref"):
        values = [normalize_md_object_ref(str(v), map_entry.get("root")) for v in values]

    prop_el = get_list_property_element(property_name, True)

    # Get existing values to check duplicates
    existing = get_complex_property_values(prop_el)

    indent = get_child_indent(properties_el)
    child_indent = f"{indent}\t"

    # Check if element is empty (self-closing)
    is_empty = len(list(prop_el)) == 0

    # If self-closing / empty, add closing whitespace
    if is_empty and not (prop_el.text and prop_el.text.strip()):
        prop_el.text = "\r\n" + indent

    for val in values:
        if val in existing:
            warn(f"{property_name} already contains '{val}', skipping")
            continue
        tag = map_entry["tag"]
        attr_str = map_entry["attr"]
        if attr_str:
            frag_xml = f"<{tag} {attr_str}>{esc_xml_text(val)}</{tag}>"
        else:
            frag_xml = f"<{tag}>{esc_xml_text(val)}</{tag}>"
        nodes = import_fragment(frag_xml)
        for node in nodes:
            insert_before_element(prop_el, node, None, child_indent)
        info(f"Added {property_name} item: {val}")
        add_count += 1


def remove_complex_property_item(property_name, values):
    global remove_count

    map_entry = complex_property_map.get(property_name)
    if map_entry and map_entry.get("expand"):
        values = [expand_data_path(str(v)) for v in values]
    if map_entry and map_entry.get("mdref"):
        values = [normalize_md_object_ref(str(v), map_entry.get("root")) for v in values]
    prop_el = get_list_property_element(property_name, False)
    if prop_el is None:
        warn(f"Property element '{property_name}' not found in Properties")
        return

    for val in values:
        found = False
        for child in list(prop_el):
            if (child.text or "").strip() == val:
                remove_node_with_whitespace(child)
                info(f"Removed {property_name} item: {val}")
                remove_count += 1
                found = True
                break
        if not found:
            warn(f"{property_name} item '{val}' not found, skipping")

    # Collapse if empty
    has_elements = any(True for _ in prop_el)
    if not has_elements:
        prop_el.text = None


def set_complex_property(property_name, values):
    global modify_count

    map_entry = complex_property_map.get(property_name)
    if not map_entry:
        die(f"Unknown complex property: {property_name}")
    if map_entry.get("expand"):
        values = [expand_data_path(str(v)) for v in values]
    if map_entry.get("mdref"):
        values = [normalize_md_object_ref(str(v), map_entry.get("root")) for v in values]

    # Пустой список на отсутствующем элементе: очищать нечего, пустой элемент не создаём
    prop_el = get_list_property_element(property_name, len(values) > 0)
    if prop_el is None:
        return

    indent = get_child_indent(properties_el)
    child_indent = f"{indent}\t"

    # Remove all existing children
    for ch in list(prop_el):
        prop_el.remove(ch)
    prop_el.text = None

    if not values:
        # Leave self-closing
        info(f"Cleared {property_name}")
        modify_count += 1
        return

    # Add closing whitespace
    prop_el.text = "\r\n" + indent

    # Add each value
    for val in values:
        tag = map_entry["tag"]
        attr_str = map_entry["attr"]
        if attr_str:
            frag_xml = f"<{tag} {attr_str}>{esc_xml_text(val)}</{tag}>"
        else:
            frag_xml = f"<{tag}>{esc_xml_text(val)}</{tag}>"
        nodes = import_fragment(frag_xml)
        for node in nodes:
            insert_before_element(prop_el, node, None, child_indent)

    count = len(values)
    info(f"Set {property_name}: {count} items")
    modify_count += 1


# ============================================================
# Save helpers
# ============================================================


def _detect_xml_style(path):
    """Стиль существующего файла для round-trip-сохранения: BOM / EOL / регистр encoding /
    финальный перенос. None → файл новый (сохранить текущее поведение)."""
    try:
        raw = open(path, "rb").read()
    except OSError:
        return None
    bom = raw.startswith(b"\xef\xbb\xbf")
    body = raw[3:] if bom else raw
    crlf = b"\r\n" in body
    m = re.search(rb'encoding="([^"]+)"', body[:200])
    enc = m.group(1).decode("ascii") if m else "utf-8"
    final_nl = body.endswith(b"\n")
    return {"bom": bom, "crlf": crlf, "enc": enc, "final_nl": final_nl}


def _finalize_xml_bytes(xml_bytes, style):
    """Привести байты к стилю оригинала; для НОВОГО файла (style is None) — к канону
    выгрузки Конфигуратора: encoding="UTF-8", CRLF в разделителях, без перевода в конце."""
    enc_decl = style["enc"] if style else "UTF-8"
    xml_bytes = xml_bytes.replace(
        b"<?xml version='1.0' encoding='UTF-8'?>",
        b'<?xml version="1.0" encoding="' + enc_decl.encode("ascii") + b'"?>')
    # Канонизировать переносы к LF (убирает &#13; от \r в tail'ах)
    xml_bytes = (xml_bytes.replace(b"&#13;\n", b"\n").replace(b"&#13;", b"")
                 .replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
    # Финальный перенос — как в оригинале (новый файл → нет, канон #57)
    want_final_nl = style["final_nl"] if style else False
    xml_bytes = xml_bytes.rstrip(b"\n")
    if want_final_nl:
        xml_bytes += b"\n"
    # EOL — как в оригинале (новый файл → CRLF, канон #57)
    if (style["crlf"] if style else True):
        xml_bytes = xml_bytes.replace(b"\n", b"\r\n")
    return xml_bytes


def save_xml(tree, path):
    """Save XML tree preserving the existing file's BOM/EOL/encoding-case/final-newline."""
    style = _detect_xml_style(path)
    xml_bytes = etree.tostring(tree, xml_declaration=True, encoding="UTF-8")
    # Костыль, возвращавший xmlns:d5p1 (lxml выбрасывал его как неиспользуемый, ведь
    # префикс встречается только в тексте узла), удалён вместе с переходом на корневой
    # cfg: — объявление теперь берётся из шапки самого файла и не требует починки.
    xml_bytes = _finalize_xml_bytes(xml_bytes, style)
    with open(path, "wb") as f:
        if style is None or style["bom"]:
            f.write(b"\xef\xbb\xbf")
        f.write(xml_bytes)


# ============================================================
# Main
# ============================================================

# ============================================================
# Predefined data (Ext/Predefined.xml) — add предопределённых (Catalog/ChartOfCharacteristicTypes).
# Существующие <Item id=GUID> сохраняются побайтово (текстовый append), новые получают свежий GUID.
# ============================================================

predef_xsi_type_by_obj = {
    'Catalog': 'CatalogPredefinedItems',
    'ChartOfCharacteristicTypes': 'PlanOfCharacteristicKindPredefinedItems',
}


def get_predefined_path():
    return os.path.join(os.path.dirname(resolved_path), obj_name, "Ext", "Predefined.xml")


def get_object_code_type():
    for ch in properties_el:
        if localname(ch) == 'CodeType':
            return (ch.text or '').strip()
    return 'String'


def resolve_predef_item(val):
    if isinstance(val, str):
        s = val
        desc_raw = None
        has_desc = False
        m = re.search(r'\[(.*)\]', s)
        if m:
            desc_raw = m.group(1)
            has_desc = True
            s = re.sub(r'\s*\[.*\]', '', s)
        mm = re.match(r'^\s*(?:\(([^)]*)\)\s*)?(\S+)\s*$', s.strip())
        name = mm.group(2) if mm else s.strip()
        code = mm.group(1) if (mm and mm.group(1) is not None) else ''
        desc = desc_raw if has_desc else split_camel_case(name)
        return {'name': name, 'code': code, 'desc': desc, 'isFolder': False, 'children': []}

    def gv(o, keys):
        for k in keys:
            if isinstance(o, dict) and k in o:
                return o[k]
        return None
    name = str(gv(val, ['name', 'имя']) or '')
    code_v = gv(val, ['code', 'код'])
    code = str(code_v) if code_v is not None else ''
    has_desc = isinstance(val, dict) and ('description' in val or 'наименование' in val)
    desc_v = gv(val, ['description', 'наименование'])
    desc = str(desc_v) if has_desc else split_camel_case(name)
    is_folder = to_dsl_bool(gv(val, ['isFolder', 'группа']), 'isFolder', False)
    subs = gv(val, ['childItems', 'подчиненные'])
    return {'name': name, 'code': code, 'desc': desc if desc is not None else '',
            'isFolder': is_folder, 'children': list(subs) if subs else []}


def build_predef_item_xml(indent, val, code_type, is_extension):
    r = resolve_predef_item(val)
    parts = [f'{indent}<Item id="{new_uuid()}">']
    parts.append(f'{indent}\t<Name>{esc_xml_text(r["name"])}</Name>')
    if not r['code']:
        parts.append(f'{indent}\t<Code/>')
    elif code_type == 'Number':
        parts.append(f'{indent}\t<Code xsi:type="xs:decimal">{esc_xml_text(r["code"])}</Code>')
    else:
        parts.append(f'{indent}\t<Code>{esc_xml_text(r["code"])}</Code>')
    if r['desc'] == '':
        parts.append(f'{indent}\t<Description/>')
    else:
        parts.append(f'{indent}\t<Description>{esc_xml_text(r["desc"])}</Description>')
    parts.append(f'{indent}\t<IsFolder>{"true" if r["isFolder"] else "false"}</IsFolder>')
    if is_extension:
        parts.append(f'{indent}\t<ExtensionState>Native</ExtensionState>')
    if r['children']:
        parts.append(f'{indent}\t<ChildItems>')
        for c in r['children']:
            parts.append(build_predef_item_xml(indent + '\t\t', c, code_type, is_extension).rstrip('\r\n'))
        parts.append(f'{indent}\t</ChildItems>')
    parts.append(f'{indent}</Item>')
    return '\r\n'.join(parts) + '\r\n'


def add_predefined_items(items):
    global add_count
    xsi_type = predef_xsi_type_by_obj.get(obj_type)
    if not xsi_type:
        print(f"add-predefined: тип объекта '{obj_type}' не поддержан (только Catalog, ChartOfCharacteristicTypes)", file=sys.stderr)
        sys.exit(1)
    is_extension = object_is_adopted()
    if is_extension:
        if format_rank < 219:
            die(f"add-predefined: adopted object with own predefined items requires format 2.19+ (file is {format_version})")
        ensure_predefined_property_state()
    code_type = get_object_code_type()
    version = xml_root.get("version")
    path = get_predefined_path()
    item_list = items if isinstance(items, list) else [items]
    items_xml = ''.join(build_predef_item_xml('\t', it, code_type, is_extension) for it in item_list)
    if path in pending_writes:
        text = pending_writes[path].replace('</PredefinedData>', items_xml + '</PredefinedData>')
    elif os.path.exists(path):
        # newline='' => без трансляции переводов строк: иначе CRLF молча схлопнется
        # в LF при чтении и файл будет переписан в LF (#44/#46/#47).
        with open(path, 'r', encoding='utf-8-sig', newline='') as f:
            text = f.read()
        text = text.replace('</PredefinedData>', items_xml + '</PredefinedData>')
    else:
        hdr = ('<?xml version="1.0" encoding="UTF-8"?>\r\n<PredefinedData xmlns="http://v8.1c.ru/8.3/xcf/predef" '
               'xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xr="http://v8.1c.ru/8.3/xcf/readable" '
               'xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
               f'xsi:type="{xsi_type}" version="{version}">\r\n')
        text = hdr + items_xml + '</PredefinedData>'
    # Без перевода строки в конце — канон #57. Срезаем в ОБЕИХ ветках: файл, созданный
    # прежней версией навыка, мог унести хвост, а PS-порт срезает безусловно.
    pending_writes[path] = text.rstrip('\r\n')
    info(f"Added {len(item_list)} predefined item(s) -> {path}")
    add_count += len(item_list)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    global xml_tree, xml_root, obj_element, obj_type, md_ns
    global properties_el, child_objects_el, obj_name, resolved_path
    global add_count, remove_count, modify_count, warn_count

    valid_operations = [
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
        "set-dataLockFields", "set-registeredDocuments",
    ]

    parser = argparse.ArgumentParser(description="Edit existing 1C metadata object XML", allow_abbrev=False)
    parser.add_argument("-DefinitionFile", default=None, help="JSON definition file")
    parser.add_argument("-ObjectPath", "-Path", required=True, help="Path to object XML or directory")
    parser.add_argument("-Operation", default=None, choices=valid_operations, help="Inline operation")
    parser.add_argument("-Value", default=None, help="Inline value")
    parser.add_argument("-NoValidate", action="store_true", help="Skip auto-validation")
    args = ci_parse_args(parser)

    # --- Mode validation ---
    if args.DefinitionFile and args.Operation:
        die("Cannot use both -DefinitionFile and -Operation")
    if not args.DefinitionFile and not args.Operation:
        die("Either -DefinitionFile or -Operation is required")

    # --- Load JSON definition (DefinitionFile mode) ---
    definition = None
    if args.DefinitionFile:
        if not os.path.exists(args.DefinitionFile):
            die(f"Definition file not found: {args.DefinitionFile}")
        definition = ci_json(parse_json_input(read_json_file(args.DefinitionFile), args.DefinitionFile))

    # --- Resolve object path ---
    object_path = args.ObjectPath
    if os.path.isdir(object_path):
        dir_name = os.path.basename(object_path)
        candidate = os.path.join(object_path, f"{dir_name}.xml")
        sibling = os.path.join(os.path.dirname(object_path), f"{dir_name}.xml")
        if os.path.exists(candidate):
            object_path = candidate
        elif os.path.exists(sibling):
            object_path = sibling
        else:
            die(f"Directory given but no {dir_name}.xml found inside or as sibling")

    # File not found -- check Dir/Name/Name.xml -> Dir/Name.xml
    if not os.path.exists(object_path):
        file_name = os.path.splitext(os.path.basename(object_path))[0]
        parent_dir = os.path.dirname(object_path)
        parent_dir_name = os.path.basename(parent_dir)
        if file_name == parent_dir_name:
            candidate = os.path.join(os.path.dirname(parent_dir), f"{file_name}.xml")
            if os.path.exists(candidate):
                object_path = candidate

    if not os.path.exists(object_path):
        die(f"Object file not found: {object_path}")

    resolved_path = os.path.abspath(object_path)

    assert_edit_allowed(resolved_path, "editable")

    # --- Load XML ---
    xml_parser = etree.XMLParser(remove_blank_text=False)
    xml_tree = etree.parse(resolved_path, xml_parser)
    xml_root = xml_tree.getroot()

    # Префикс current-config берём из объявлений корня — им и пишем ссылочные типы.
    global cfg_prefix, is_format_221, format_version, format_rank
    cfg_prefix = next((p for p, u in (xml_root.nsmap or {}).items() if u == CFG_NS and p), None)
    _fv = xml_root.get("version") or "2.17"
    _m = re.match(r'^(\d+)\.(\d+)$', _fv)
    is_format_221 = bool(_m) and int(_m.group(1)) * 100 + int(_m.group(2)) >= 221
    format_rank = (int(_m.group(1)) * 100 + int(_m.group(2))) if _m else 217
    format_version = _fv

    # --- Detect object type ---
    if localname(xml_root) != "MetaDataObject":
        die(f"Root element must be MetaDataObject, got: {localname(xml_root)}")

    # Find the first child element -- this is the object type element
    obj_element = None
    for child in xml_root:
        obj_element = child
        break
    if obj_element is None:
        die("No object element found under MetaDataObject")

    obj_type = localname(obj_element)
    md_ns = etree.QName(obj_element.tag).namespace or ""

    # Find Properties and ChildObjects
    properties_el = None
    child_objects_el = None
    for child in obj_element:
        ln = localname(child)
        if ln == "Properties":
            properties_el = child
        if ln == "ChildObjects":
            child_objects_el = child

    if properties_el is None:
        die(f"No <Properties> found in {obj_type}")

    # Extract object name
    obj_name = ""
    for child in properties_el:
        if localname(child) == "Name":
            obj_name = (child.text or "").strip()
            break

    info(f"Object: {obj_type}.{obj_name}")

    # --- Inline mode conversion ---
    if args.Operation:
        definition = convert_inline_to_definition(args.Operation, args.Value or "")

    if definition is None:
        die("No definition loaded")

    # --- Process complex property operations ---
    if "_complex" in definition and definition["_complex"]:
        for cop in definition["_complex"]:
            action = cop["action"]
            if action == "add":
                add_complex_property_item(cop["property"], cop["values"])
            elif action == "remove":
                remove_complex_property_item(cop["property"], cop["values"])
            elif action == "set":
                set_complex_property(cop["property"], cop["values"])

    # --- Process standard operations ---
    for prop_name, prop_value in definition.items():
        if prop_name == "_complex":
            continue
        op_key = resolve_operation_key(prop_name)
        if not op_key:
            die(f"Unknown operation: {prop_name}")

        if op_key == "add":
            process_add(prop_value)
        elif op_key == "remove":
            process_remove(prop_value)
        elif op_key == "modify":
            process_modify(prop_value)

    # --- Save XML ---
    save_xml(xml_tree, resolved_path)
    info(f"Saved: {resolved_path}")

    for pw_path, pw_text in pending_writes.items():
        os.makedirs(os.path.dirname(pw_path), exist_ok=True)
        with open(pw_path, "wb") as fh:
            fh.write(b"\xef\xbb\xbf")
            fh.write(pw_text.encode("utf-8"))

    # --- Auto-validate ---
    if not args.NoValidate:
        # Внешняя обработка/отчёт — автономный объект, meta-validate его не знает (#108).
        validate_skill = "epf-validate" if obj_type in ("ExternalDataProcessor", "ExternalReport") else "meta-validate"
        script_dir = os.path.dirname(os.path.abspath(__file__))
        validate_script = os.path.normpath(os.path.join(script_dir, "..", "..", validate_skill, "scripts", f"{validate_skill}.py"))
        if os.path.exists(validate_script):
            print()
            print(f"--- Running {validate_skill} ---")
            python_exe = sys.executable
            # Буфер stdout сбросить до запуска: иначе вывод дочернего процесса обгоняет наш.
            sys.stdout.flush()
            subprocess.run([python_exe, validate_script, "-ObjectPath", resolved_path])
        else:
            print()
            print(f"[SKIP] {validate_skill} not found at: {validate_script}")

    # --- Summary ---
    print()
    print("=== meta-edit summary ===")
    print(f"  Object:   {obj_type}.{obj_name}")
    print(f"  Added:    {add_count}")
    print(f"  Removed:  {remove_count}")
    print(f"  Modified: {modify_count}")
    if warn_count > 0:
        print(f"  Warnings: {warn_count}")

    total_changes = add_count + remove_count + modify_count
    if total_changes == 0:
        print("  No changes applied.")

    sys.exit(0)


if __name__ == "__main__":
    main()
