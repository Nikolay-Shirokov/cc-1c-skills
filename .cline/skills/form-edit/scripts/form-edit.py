# form-edit v1.64 — Edit 1C managed form elements (Python port)
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import argparse
import bisect
import contextlib
import copy
import io
import json
import os
import re
import sys
import uuid

from lxml import etree

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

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


# ── arg parsing ──────────────────────────────────────────────

parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument("-FormPath", "-Path", required=True)
parser.add_argument("-JsonPath", required=True)
args = ci_parse_args(parser)

form_path = args.FormPath
json_path = args.JsonPath

# ── namespaces ───────────────────────────────────────────────

FORM_NS = "http://v8.1c.ru/8.3/xcf/logform"
V8_NS = "http://v8.1c.ru/8.1/data/core"
NS = {
    "f": FORM_NS,
    "v8": V8_NS,
}

# Все пространства имён корня формы — эмиттер пишет xsi:type, ent:, style: и др.
ALL_NS_DECL = (
    'xmlns="http://v8.1c.ru/8.3/xcf/logform"'
    ' xmlns:app="http://v8.1c.ru/8.2/managed-application/core"'
    ' xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config"'
    ' xmlns:dcscor="http://v8.1c.ru/8.1/data-composition-system/core"'
    ' xmlns:dcssch="http://v8.1c.ru/8.1/data-composition-system/schema"'
    ' xmlns:dcsset="http://v8.1c.ru/8.1/data-composition-system/settings"'
    ' xmlns:ent="http://v8.1c.ru/8.1/data/enterprise"'
    ' xmlns:lf="http://v8.1c.ru/8.2/managed-application/logform"'
    ' xmlns:style="http://v8.1c.ru/8.1/data/ui/style"'
    ' xmlns:sys="http://v8.1c.ru/8.1/data/ui/fonts/system"'
    ' xmlns:v8="http://v8.1c.ru/8.1/data/core"'
    ' xmlns:v8ui="http://v8.1c.ru/8.1/data/ui"'
    ' xmlns:web="http://v8.1c.ru/8.1/data/ui/colors/web"'
    ' xmlns:win="http://v8.1c.ru/8.1/data/ui/colors/windows"'
    ' xmlns:xr="http://v8.1c.ru/8.3/xcf/readable"'
    ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
    ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
)


def local_name(node):
    return etree.QName(node.tag).localname


# ── helpers ──────────────────────────────────────────────────


if not os.path.exists(form_path):
    print(f"File not found: {form_path}", file=sys.stderr)
    sys.exit(1)
if not os.path.exists(json_path):
    print(f"File not found: {json_path}", file=sys.stderr)
    sys.exit(1)

resolved_form_path = os.path.abspath(form_path)
assert_edit_allowed(resolved_form_path, "editable")
xml_parser = etree.XMLParser(remove_blank_text=False)
try:
    tree = etree.parse(resolved_form_path, xml_parser)
except etree.XMLSyntaxError as e:
    print(f"[ERROR] XML parse error: {e}")
    sys.exit(1)

root = tree.getroot()

# ── 2. Load JSON ────────────────────────────────────────────

defn = ci_json(parse_json_input(read_json_file(json_path), json_path))


# Флаг main строкой или числом ("true", 1) — как булево: иначе порты расходятся (PS `-eq $true` принимает
# строку и 1, Python `is True` — нет)
def normalize_main_flag(attrs):
    for a in (attrs if isinstance(attrs, list) else []):
        if not isinstance(a, dict) or 'main' not in a:
            continue
        v = a['main']
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ('true', 'false'):
                a['main'] = s == 'true'
        elif isinstance(v, int) and not isinstance(v, bool) and v in (0, 1):
            a['main'] = v == 1


normalize_main_flag(defn.get('attributes'))

# ── 3. Form name + header ───────────────────────────────────

form_name = os.path.splitext(os.path.basename(form_path))[0]
parent_dir = os.path.dirname(resolved_form_path)
if parent_dir:
    ext_dir = os.path.basename(parent_dir)
    if ext_dir == "Ext":
        form_dir = os.path.dirname(parent_dir)
        if form_dir:
            form_name = os.path.basename(form_dir)

print(f"=== form-edit: {form_name} ===")
print()

# ── 4. Scan max IDs per pool ────────────────────────────────

next_elem_id = 0
next_attr_id = 0
next_cmd_id = 0


def _scan_id(node, attr="id"):
    val = node.get(attr)
    if val and val != "-1":
        try:
            return int(val)
        except ValueError:
            pass
    return -1


# Scan element IDs
root_ci = root.find("f:ChildItems", NS)
if root_ci is not None:
    for elem in root_ci.iter():
        v = _scan_id(elem)
        if v > next_elem_id:
            next_elem_id = v

# Командная панель формы: сама (id=-1) и её кнопки — из того же пула, что и элементы
acb = root.find("f:AutoCommandBar", NS)
if acb is not None:
    for elem in acb.iter():
        v = _scan_id(elem)
        if v > next_elem_id:
            next_elem_id = v

# Scan attribute IDs (including column IDs - same pool)
for attr_el in root.findall("f:Attributes/f:Attribute", NS):
    v = _scan_id(attr_el)
    if v > next_attr_id:
        next_attr_id = v
    for col_el in attr_el.findall("f:Columns/f:Column", NS):
        v = _scan_id(col_el)
        if v > next_attr_id:
            next_attr_id = v

# Scan command IDs
for cmd_el in root.findall("f:Commands/f:Command", NS):
    v = _scan_id(cmd_el)
    if v > next_cmd_id:
        next_cmd_id = v

next_elem_id += 1
next_attr_id += 1
next_cmd_id += 1

# Префикс имён расширения — <NamePrefix> ближайшего вверх Configuration.xml; "" — не расширение или не задан.
def get_extension_name_prefix(d):
    while d:
        cfg = os.path.join(d, 'Configuration.xml')
        if os.path.isfile(cfg):
            with open(cfg, encoding='utf-8-sig', errors='replace') as f:
                m = re.search(r'<NamePrefix>([^<]*)</NamePrefix>', f.read())
            return m.group(1) if m else ''
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return ''


# --- 4b. Auto-detect extension mode (BaseForm present) ---
is_extension = False
_ext_name_prefix = ''
base_form = root.find("f:BaseForm", NS)
if base_form is not None:
    is_extension = True
    _ext_name_prefix = get_extension_name_prefix(os.path.dirname(resolved_form_path))
    if next_attr_id < 1000000:
        next_attr_id = 1000000
    if next_cmd_id < 1000000:
        next_cmd_id = 1000000
    if next_elem_id < 1000000:
        next_elem_id = 1000000


def new_elem_id():
    global next_elem_id
    _id = next_elem_id
    next_elem_id += 1
    return _id


def new_attr_id():
    global next_attr_id
    _id = next_attr_id
    next_attr_id += 1
    return _id


def new_cmd_id():
    global next_cmd_id
    _id = next_cmd_id
    next_cmd_id += 1
    return _id


def new_id():
    """Id элемента — из пула элементов (у формы расширения — со сдвигом 1000000)."""
    return new_elem_id()

# ── 5. Fragment helpers (StringBuilder + Emit-* from form-compile) ──

xml_lines = []


def X(text):
    xml_lines.append(text)


# --- Type emitter ---

def _assert_edit_unique(name, seen, ctx):
    # Уникальность имён внутри JSON-определения (1С: своя коллекция — свой неймспейс).
    # имена 1С регистронезависимы — как @{} в PS
    if name.lower() in seen:
        print(f"[ERROR] Duplicate {ctx} '{name}' in JSON definition — names must be unique in 1C form")
        sys.exit(1)
    seen.add(name.lower())


# ── 5b. Эмиттер элементов — общий с form-compile (эталон там; копии держит check-inline-drift) ──

QUERY_BASE_DIR = os.getcwd()

CANON_FILTER_ID = 'dfcece9d-5077-440b-b6b3-45a5cb4538eb'

CANON_ORDER_ID = '88619765-ccb3-46c6-ac52-38e9c992ebd4'

CANON_CA_ID = 'b75fecce-942b-4aed-abc9-e6a02e460fb3'

CANON_ITEMS_ID = '911b6018-f537-43e8-a417-da56b22f9aec'

COMPARISON_TYPES = {
    '=': 'Equal', '<>': 'NotEqual',
    '>': 'Greater', '>=': 'GreaterOrEqual',
    '<': 'Less', '<=': 'LessOrEqual',
    'in': 'InList', 'notIn': 'NotInList',
    'inHierarchy': 'InHierarchy', 'inListByHierarchy': 'InListByHierarchy',
    'contains': 'Contains', 'notContains': 'NotContains',
    'beginsWith': 'BeginsWith', 'notBeginsWith': 'NotBeginsWith',
    'like': 'Like', 'notLike': 'NotLike',
    'подобно': 'Like', 'неподобно': 'NotLike',  # рус. синоним
    'filled': 'Filled', 'notFilled': 'NotFilled',
}

_COMPARISON_TYPES_CI = {k.lower(): v for k, v in COMPARISON_TYPES.items()}

_REF_TYPE_RE = re.compile(
    r'^(Перечисление|Справочник|ПланСчетов|Документ|ПланВидовХарактеристик|ПланВидовРасчета|'
    r'БизнесПроцесс|Задача|РегистрСведений|ПланОбмена|Catalog|Enum|Document|ChartOfAccounts|'
    r'ChartOfCharacteristicTypes|ChartOfCalculationTypes|BusinessProcess|Task|'
    r'InformationRegister|ExchangePlan)\.')

_CALC_RESTRICT_MAP = {'noField': 'field', 'noFilter': 'condition', 'noCondition': 'condition',
                      'noGroup': 'group', 'noOrder': 'order'}

_DCS_COMMON_NS = 'http://v8.1c.ru/8.1/data-composition-system/common'

_seen_element_names = set()  # пул имён элементов (глобально по всей форме)

# --- Каталог событий формы (генерируется) ---
# Tag ("Form" for the form itself) -> event -> (handler suffix, compile directive, params,
# platform the event exists since ("" = 8.3.20), restriction). Params: a string or a tuple
# ("platform", "params", ...) — the signature from that platform on. Restriction: a table data source
# (DynamicList) or, for the form, the owners whose forms have the event (by the main attribute). Last —
# the event position in <Events>: the platform writes events in this order whatever the input order.
# Sources: Syntax Assistant 8.3.20-8.5, standard configurations (28.5k forms), load test on 7 platforms.
# Regenerate: python debug/form-handlers/gen_event_catalog.py
def get_form_event_catalog():
    return {
        "CalendarField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0414\u0430\u0442\u0430", "", "", 1),
            "OnPeriodOutput": ("\u041f\u0440\u0438\u0412\u044b\u0432\u043e\u0434\u0435\u041f\u0435\u0440\u0438\u043e\u0434\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0444\u043e\u0440\u043c\u043b\u0435\u043d\u0438\u0435\u041f\u0435\u0440\u0438\u043e\u0434\u0430", "", "", 2),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0414\u0430\u0442\u0430", "", "", 3),
            "OnActivateDate": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u0414\u0430\u0442\u044b", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 4),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 5),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0414\u0430\u0442\u0430", "", "", 6),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 7),
        },
        "ChartField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435\u0414\u0438\u0430\u0433\u0440\u0430\u043c\u043c\u044b, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "DetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
            "OnActivate": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 3),
        },
        "CheckBoxField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
        },
        "DendrogramField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435\u0414\u0435\u043d\u0434\u0440\u043e\u0433\u0440\u0430\u043c\u043c\u044b, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
        },
        "ExtendedTooltip": {
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "URLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
        },
        "Form": {
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u0438\u0441\u0438", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 0),
            "BeforeReopenFromOtherServer": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0440\u0435\u043e\u0442\u043a\u0440\u044b\u0442\u0438\u0435\u043c\u0421\u0414\u0440\u0443\u0433\u043e\u0433\u043e\u0421\u0435\u0440\u0432\u0435\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b, \u041e\u0442\u043a\u0430\u0437", "", "", 1),
            "ValueChoice": ("\u0412\u044b\u0431\u043e\u0440\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 2),
            "OnReopenFromOtherServer": ("\u041f\u0440\u0438\u041f\u0435\u0440\u0435\u043e\u0442\u043a\u0440\u044b\u0442\u0438\u0438\u0421\u0414\u0440\u0443\u0433\u043e\u0433\u043e\u0421\u0435\u0440\u0432\u0435\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 3),
            "OnSaveDataInSettingsAtServer": ("\u041f\u0440\u0438\u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u0438\u0438\u0414\u0430\u043d\u043d\u044b\u0445\u0412\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0430\u0445\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "", 4),
            "ChoiceProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0412\u044b\u0431\u043e\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0412\u044b\u0431\u0440\u0430\u043d\u043d\u043e\u0435\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a\u0412\u044b\u0431\u043e\u0440\u0430", "", "", 5),
            "BeforeLoadVariantAtServer": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u043e\u0439\u0412\u0430\u0440\u0438\u0430\u043d\u0442\u0430\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 6),
            "AfterWriteAtServer": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u0422\u0435\u043a\u0443\u0449\u0438\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u0438\u0441\u0438", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 7),
            "OnPasteFromClipboard": ("\u041f\u0440\u0438\u0412\u0441\u0442\u0430\u0432\u043a\u0435\u0418\u0437\u0411\u0443\u0444\u0435\u0440\u0430\u041e\u0431\u043c\u0435\u043d\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.24", "", 8),
            "BeforeStart": ("\u041f\u0435\u0440\u0435\u0434\u0421\u0442\u0430\u0440\u0442\u043e\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0442\u043a\u0430\u0437", "", "BusinessProcess", 9),
            "NotificationProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041e\u043f\u043e\u0432\u0435\u0449\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0418\u043c\u044f\u0421\u043e\u0431\u044b\u0442\u0438\u044f, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a", "", "", 10),
            "OnReadAtServer": ("\u041f\u0440\u0438\u0427\u0442\u0435\u043d\u0438\u0438\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u0422\u0435\u043a\u0443\u0449\u0438\u0439\u041e\u0431\u044a\u0435\u043a\u0442", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 11),
            "NewWriteProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0417\u0430\u043f\u0438\u0441\u0438\u041d\u043e\u0432\u043e\u0433\u043e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041d\u043e\u0432\u044b\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 12),
            "OnOpen": ("\u041f\u0440\u0438\u041e\u0442\u043a\u0440\u044b\u0442\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0442\u043a\u0430\u0437", "", "", 13),
            "BeforeLoadUserSettingsAtServer": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u043e\u0439\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438, \u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u044e\u0442\u0441\u044f\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u044b\u0435\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 14),
            "URLListGetProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u0421\u043f\u0438\u0441\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u044b\u0445\u0421\u0441\u044b\u043b\u043e\u043a", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0421\u043f\u0438\u0441\u043e\u043a\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u044b\u0445\u0421\u0441\u044b\u043b\u043e\u043a, \u041a\u043b\u044e\u0447\u041f\u043e\u0423\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e", "", "", 15),
            "OnSaveVariantAtServer": ("\u041f\u0440\u0438\u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u0438\u0438\u0412\u0430\u0440\u0438\u0430\u043d\u0442\u0430\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 16),
            "BeforeClose": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043a\u0440\u044b\u0442\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0442\u043a\u0430\u0437, \u0417\u0430\u0432\u0435\u0440\u0448\u0435\u043d\u0438\u0435\u0420\u0430\u0431\u043e\u0442\u044b, \u0422\u0435\u043a\u0441\u0442\u041f\u0440\u0435\u0434\u0443\u043f\u0440\u0435\u0436\u0434\u0435\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 17),
            "ExternalEvent": ("\u0412\u043d\u0435\u0448\u043d\u0435\u0435\u0421\u043e\u0431\u044b\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a, \u0421\u043e\u0431\u044b\u0442\u0438\u0435, \u0414\u0430\u043d\u043d\u044b\u0435", "", "", 18),
            "CollaborationSystemUsersAutoComplete": ("\u0410\u0432\u0442\u043e\u041f\u043e\u0434\u0431\u043e\u0440\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u0435\u0439\u0421\u0438\u0441\u0442\u0435\u043c\u044b\u0412\u0437\u0430\u0438\u043c\u043e\u0434\u0435\u0439\u0441\u0442\u0432\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0422\u0435\u043a\u0441\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u041d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u0438\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 19),
            "OnSettingsChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.5", "Report", 20),
            "URLGetProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041a\u043b\u044e\u0447, \u041f\u0440\u0435\u0434\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u0438\u0435, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 21),
            "OnReopen": ("\u041f\u0440\u0438\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u043e\u043c\u041e\u0442\u043a\u0440\u044b\u0442\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "", "", "", 22),
            "OnLoadDataFromSettingsAtServer": ("\u041f\u0440\u0438\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0435\u0414\u0430\u043d\u043d\u044b\u0445\u0418\u0437\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "", 23),
            "OnLoadUserSettingsAtServer": ("\u041f\u0440\u0438\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0435\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438, \u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u044e\u0442\u0441\u044f\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u044b\u0435\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 24),
            "OnLoadVariantAtServer": ("\u041f\u0440\u0438\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0435\u0412\u0430\u0440\u0438\u0430\u043d\u0442\u0430\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 25),
            "NavigationProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u0435\u0440\u0435\u0445\u043e\u0434\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0431\u044a\u0435\u043a\u0442\u041f\u0435\u0440\u0435\u0445\u043e\u0434\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 26),
            "OnSaveUserSettingsAtServer": ("\u041f\u0440\u0438\u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u0438\u0438\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "Report", 27),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0442\u043a\u0430\u0437, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u0438\u0441\u0438", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 28),
            "OnCreateAtServer": ("\u041f\u0440\u0438\u0421\u043e\u0437\u0434\u0430\u043d\u0438\u0438\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041e\u0442\u043a\u0430\u0437, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 29),
            "CollaborationSystemUsersChoiceFormGetProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u0424\u043e\u0440\u043c\u044b\u0412\u044b\u0431\u043e\u0440\u0430\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u0435\u0439\u0421\u0438\u0441\u0442\u0435\u043c\u044b\u0412\u0437\u0430\u0438\u043c\u043e\u0434\u0435\u0439\u0441\u0442\u0432\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u0438\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0424\u043e\u0440\u043c\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 30),
            "OnComposeResult": ("\u041f\u0440\u0438\u041a\u043e\u043c\u043f\u043e\u043d\u043e\u0432\u043a\u0435\u0420\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.5", "Report", 31),
            "ActivationProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0410\u043a\u0442\u0438\u0432\u043d\u044b\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a", "", "", 32),
            "AfterComposeResult": ("\u041f\u043e\u0441\u043b\u0435\u041a\u043e\u043c\u043f\u043e\u043d\u043e\u0432\u043a\u0438\u0420\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0420\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.5", "Report", 33),
            "OnChangeDisplaySettings": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u043e\u0432\u042d\u043a\u0440\u0430\u043d\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "", "", "", 34),
            "BeforeWriteAtServer": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041e\u0442\u043a\u0430\u0437, \u0422\u0435\u043a\u0443\u0449\u0438\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u0438\u0441\u0438", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 35),
            "OnWriteAtServer": ("\u041f\u0440\u0438\u0417\u0430\u043f\u0438\u0441\u0438\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041e\u0442\u043a\u0430\u0437, \u0422\u0435\u043a\u0443\u0449\u0438\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u0417\u0430\u043f\u0438\u0441\u0438", "", "Document, Catalog, ChartOfCharacteristicTypes, BusinessProcess, Task, InformationRegisterRecord, InformationRegisterRecordSet, Constants, ExchangePlan, ChartOfAccounts, ChartOfCalculationTypes", 36),
            "OnClose": ("\u041f\u0440\u0438\u0417\u0430\u043a\u0440\u044b\u0442\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0417\u0430\u0432\u0435\u0440\u0448\u0435\u043d\u0438\u0435\u0420\u0430\u0431\u043e\u0442\u044b", "", "", 37),
            "OnMainServerAvailabilityChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438\u0414\u043e\u0441\u0442\u0443\u043f\u043d\u043e\u0441\u0442\u0438\u041e\u0441\u043d\u043e\u0432\u043d\u043e\u0433\u043e\u0421\u0435\u0440\u0432\u0435\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 38),
            "OnUpdateUserSettingSetAtServer": ("\u041f\u0440\u0438\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0438\u0421\u043e\u0441\u0442\u0430\u0432\u0430\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "Report, SettingsComposer", 39),
            "URLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 40),
            "FillCheckProcessingAtServer": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0438\u0417\u0430\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u044f\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041e\u0442\u043a\u0430\u0437, \u041f\u0440\u043e\u0432\u0435\u0440\u044f\u0435\u043c\u044b\u0435\u0420\u0435\u043a\u0432\u0438\u0437\u0438\u0442\u044b", "", "", 41),
            "BeforeLoadDataFromSettingsAtServer": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u043e\u0439\u0414\u0430\u043d\u043d\u044b\u0445\u0418\u0437\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "", 42),
            "BeforeExecute": ("\u041f\u0435\u0440\u0435\u0434\u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041e\u0442\u043a\u0430\u0437", "", "Task", 43),
            "AddInDetachmentOnError": ("\u041e\u0442\u043a\u043b\u044e\u0447\u0435\u043d\u0438\u0435\u0412\u043d\u0435\u0448\u043d\u0435\u0439\u041a\u043e\u043c\u043f\u043e\u043d\u0435\u043d\u0442\u044b\u041f\u0440\u0438\u041e\u0448\u0438\u0431\u043a\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u0418\u043c\u044f, \u041c\u0435\u0441\u0442\u043e\u043f\u043e\u043b\u043e\u0436\u0435\u043d\u0438\u0435", "8.3.23", "", 44),
        },
        "FormattedDocumentField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 1),
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 2),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u041e\u0442\u043a\u0430\u0437", "", "", 3),
        },
        "GanttChartField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u0430\u0442\u0430", "", "", 1),
            "DetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u0430\u0442\u0430", "", "", 2),
            "BeforeCollapse": ("\u041f\u0435\u0440\u0435\u0434\u0421\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0434\u0435\u043d\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f, \u041e\u0442\u043a\u0430\u0437", "8.3.23", "", 3),
            "OnActivateInterval": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "8.3.23", "", 4),
            "OnActivateValue": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "8.3.23", "", 5),
            "BeforeExpand": ("\u041f\u0435\u0440\u0435\u0434\u0420\u0430\u0437\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0434\u0435\u043d\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f, \u041e\u0442\u043a\u0430\u0437", "8.3.23", "", 6),
            "OnIntervalEditEnd": ("\u041f\u0440\u0438\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0438\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f\u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b, \u041e\u0442\u043c\u0435\u043d\u0430\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "", "", 7),
        },
        "GeographicalSchemaField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 2),
        },
        "GraphicalSchemaField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 1),
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 2),
            "OnActivate": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 3),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u041e\u0442\u043a\u0430\u0437", "", "", 4),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 5),
        },
        "HTMLDocumentField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DocumentComplete": ("\u0414\u043e\u043a\u0443\u043c\u0435\u043d\u0442\u0421\u0444\u043e\u0440\u043c\u0438\u0440\u043e\u0432\u0430\u043d", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 1),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u041e\u0442\u043a\u0430\u0437", "", "", 2),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 3),
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 4),
            "OnClick": ("\u041f\u0440\u0438\u041d\u0430\u0436\u0430\u0442\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0421\u043e\u0431\u044b\u0442\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 5),
        },
        "InputField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "EditTextChange": ("\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0435\u0422\u0435\u043a\u0441\u0442\u0430\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0422\u0435\u043a\u0441\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "AutoComplete": ("\u0410\u0432\u0442\u043e\u041f\u043e\u0434\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0422\u0435\u043a\u0441\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u0414\u0430\u043d\u043d\u044b\u0445, \u041e\u0436\u0438\u0434\u0430\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
            "StartChoice": ("\u041d\u0430\u0447\u0430\u043b\u043e\u0412\u044b\u0431\u043e\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", ("8.3.20", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u0412\u044b\u0431\u043e\u0440\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u0435\u043c, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430"), "", "", 3),
            "MultipleValueURLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438\u041c\u043d\u043e\u0436\u0435\u0441\u0442\u0432\u0435\u043d\u043d\u043e\u0433\u043e\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0434\u0435\u043d\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "", 4),
            "MultipleValuesDelete": ("\u0423\u0434\u0430\u043b\u0435\u043d\u0438\u0435\u041c\u043d\u043e\u0436\u0435\u0441\u0442\u0432\u0435\u043d\u043d\u044b\u0445\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0439", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0434\u0435\u043d\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440\u044b, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "", 5),
            "Tuning": ("\u0420\u0435\u0433\u0443\u043b\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 6),
            "MultipleValuesAdd": ("\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u0435\u041c\u043d\u043e\u0436\u0435\u0441\u0442\u0432\u0435\u043d\u043d\u044b\u0445\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0439", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "", 7),
            "Opening": ("\u041e\u0442\u043a\u0440\u044b\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 8),
            "Creating": ("\u0421\u043e\u0437\u0434\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 9),
            "StartListChoice": ("\u041d\u0430\u0447\u0430\u043b\u043e\u0412\u044b\u0431\u043e\u0440\u0430\u0418\u0437\u0421\u043f\u0438\u0441\u043a\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 10),
            "Clearing": ("\u041e\u0447\u0438\u0441\u0442\u043a\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 11),
            "TextEditEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u0412\u0432\u043e\u0434\u0430\u0422\u0435\u043a\u0441\u0442\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0422\u0435\u043a\u0441\u0442, \u0414\u0430\u043d\u043d\u044b\u0435\u0412\u044b\u0431\u043e\u0440\u0430, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u0414\u0430\u043d\u043d\u044b\u0445, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 12),
            "MultipleValueOpening": ("\u041e\u0442\u043a\u0440\u044b\u0442\u0438\u0435\u041c\u043d\u043e\u0436\u0435\u0441\u0442\u0432\u0435\u043d\u043d\u043e\u0433\u043e\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0434\u0435\u043d\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "", 13),
            "ChoiceProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0412\u044b\u0431\u043e\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", ("8.3.20", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u043e\u0435\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u043e\u0435\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435\u0414\u0430\u043d\u043d\u044b\u0435, \u0412\u044b\u0431\u043e\u0440\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u0435\u043c, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430"), "", "", 14),
            "CommandGenerateProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0424\u043e\u0440\u043c\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f\u041a\u043e\u043c\u0430\u043d\u0434", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041a\u043e\u043c\u0430\u043d\u0434, \u041a\u043e\u043c\u0430\u043d\u0434\u044b", "8.3.23", "", 15),
        },
        "LabelDecoration": {
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "URLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
        },
        "LabelField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "URLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
        },
        "PDFDocumentField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "8.3.23", "", 0),
            "URLClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "", 1),
        },
        "Pages": {
            "OnCurrentPageChange": ("\u041f\u0440\u0438\u0421\u043c\u0435\u043d\u0435\u0421\u0442\u0440\u0430\u043d\u0438\u0446\u044b", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0422\u0435\u043a\u0443\u0449\u0430\u044f\u0421\u0442\u0440\u0430\u043d\u0438\u0446\u0430", "", "", 0),
        },
        "PeriodField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0414\u0430\u0442\u0430", "", "", 1),
        },
        "PictureDecoration": {
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 0),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 1),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 3),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 4),
        },
        "PictureField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 1),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 2),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 3),
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 4),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 5),
        },
        "PlannerField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u0430\u0442\u0430, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439", "", "", 1),
            "BeforeCollapseDimensionItem": ("\u041f\u0435\u0440\u0435\u0434\u0421\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0430\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439, \u041e\u0442\u043a\u0430\u0437", "", "", 2),
            "TimeScaleItemClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0435\u0428\u043a\u0430\u043b\u044b\u0412\u0440\u0435\u043c\u0435\u043d\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0428\u043a\u0430\u043b\u044b\u0412\u0440\u0435\u043c\u0435\u043d\u0438, \u0414\u0430\u0442\u0430", "", "", 3),
            "BeforeCreate": ("\u041f\u0435\u0440\u0435\u0434\u0421\u043e\u0437\u0434\u0430\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0447\u0430\u043b\u043e, \u041a\u043e\u043d\u0435\u0446, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439, \u0422\u0435\u043a\u0441\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 4),
            "InsideDragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f\u0412\u043d\u0443\u0442\u0440\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u0430\u0440\u0438\u0430\u043d\u0442\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u044f\u0413\u0440\u0430\u043d\u0438\u0446, \u0414\u0435\u0439\u0441\u0442\u0432\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u041e\u0442\u043a\u0430\u0437", "", "", 5),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 6),
            "DimensionItemClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0435\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 7),
            "OnCurrentRepresentationPeriodChange": ("\u041f\u0440\u0438\u0421\u043c\u0435\u043d\u0435\u0422\u0435\u043a\u0443\u0449\u0435\u0433\u043e\u041f\u0435\u0440\u0438\u043e\u0434\u0430\u041e\u0442\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0422\u0435\u043a\u0443\u0449\u0438\u0435\u041f\u0435\u0440\u0438\u043e\u0434\u044b\u041e\u0442\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 8),
            "OnEditEnd": ("\u041f\u0440\u0438\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0438\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u043e\u0432\u044b\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0442\u043c\u0435\u043d\u0430\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "", "", 9),
            "WrappedTimeScaleHeaderClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u041f\u0435\u0440\u0435\u043d\u0435\u0441\u0435\u043d\u043d\u043e\u043c\u0417\u0430\u0433\u043e\u043b\u043e\u0432\u043a\u0435\u0428\u043a\u0430\u043b\u044b\u0412\u0440\u0435\u043c\u0435\u043d\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0430\u0442\u0430", "", "", 10),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 11),
            "BeforeDelete": ("\u041f\u0435\u0440\u0435\u0434\u0423\u0434\u0430\u043b\u0435\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0442\u043a\u0430\u0437", "", "", 12),
            "BeforeExpandDimensionItem": ("\u041f\u0435\u0440\u0435\u0434\u0420\u0430\u0437\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0430\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u044f, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439, \u041e\u0442\u043a\u0430\u0437", "", "", 13),
            "BeforeStartEdit": ("\u041f\u0435\u0440\u0435\u0434\u041d\u0430\u0447\u0430\u043b\u043e\u043c\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u043e\u0432\u044b\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 14),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u0430\u0442\u0430, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f\u0418\u0437\u043c\u0435\u0440\u0435\u043d\u0438\u0439", "", "", 15),
            "CommandGenerateProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0424\u043e\u0440\u043c\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f\u041a\u043e\u043c\u0430\u043d\u0434", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", ("8.3.20", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b, \u041a\u043e\u043c\u0430\u043d\u0434\u044b, \u041a\u043e\u043c\u0430\u043d\u0434\u0430\u041f\u043e\u0423\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e", "8.3.23", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041a\u043e\u043c\u0430\u043d\u0434, \u041a\u043e\u043c\u0430\u043d\u0434\u044b, \u041a\u043e\u043c\u0430\u043d\u0434\u0430\u041f\u043e\u0423\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e"), "", "", 16),
            "BeforeStartQuickEdit": ("\u041f\u0435\u0440\u0435\u0434\u041d\u0430\u0447\u0430\u043b\u043e\u043c\u0411\u044b\u0441\u0442\u0440\u043e\u0433\u043e\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 17),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 18),
            "OnActivate": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 19),
            "URLClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 20),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 21),
            "PlannerActionClick": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435\u041d\u0430\u0414\u0435\u0439\u0441\u0442\u0432\u0438\u0435\u041f\u043b\u0430\u043d\u0438\u0440\u043e\u0432\u0449\u0438\u043a\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u042d\u043b\u0435\u043c\u0435\u043d\u0442\u041f\u043b\u0430\u043d\u0438\u0440\u043e\u0432\u0449\u0438\u043a\u0430, \u0414\u0435\u0439\u0441\u0442\u0432\u0438\u0435\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0430\u041f\u043b\u0430\u043d\u0438\u0440\u043e\u0432\u0449\u0438\u043a\u0430", "", "", 22),
        },
        "ProgressBarField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
        },
        "RadioButtonField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
        },
        "SpreadSheetDocumentField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "URLProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430\u0424\u043e\u0440\u043c\u0430\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e\u0439\u0421\u0442\u0440\u043e\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.24", "", 1),
            "AdditionalDetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u043e\u0439\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", ("8.3.20", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b", "8.5", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b, \u0412\u0441\u0435\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438\u041e\u0431\u043b\u0430\u0441\u0442\u0438, \u0414\u043b\u044f\u041f\u0430\u043d\u0435\u043b\u0438\u0414\u0435\u0439\u0441\u0442\u0432\u0438\u0439"), "", "", 2),
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u041e\u0431\u043b\u0430\u0441\u0442\u044c", "", "", 3),
            "OnActivate": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 4),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0431\u043b\u0430\u0441\u0442\u044c, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 5),
            "DetailProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0420\u0430\u0441\u0448\u0438\u0444\u0440\u043e\u0432\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b", "", "", 6),
            "OnChangeAreaContent": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438\u0421\u043e\u0434\u0435\u0440\u0436\u0438\u043c\u043e\u0433\u043e\u041e\u0431\u043b\u0430\u0441\u0442\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0431\u043b\u0430\u0441\u0442\u044c, \u0414\u043e\u043f\u043e\u043b\u043d\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0435\u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b", "", "", 7),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 8),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 9),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u041e\u0431\u043b\u0430\u0441\u0442\u044c", "", "", 10),
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 11),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u041e\u0442\u043a\u0430\u0437", "", "", 12),
            "OnGenerateToolTipText": ("\u041f\u0440\u0438\u0424\u043e\u0440\u043c\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0438\u0422\u0435\u043a\u0441\u0442\u0430\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0431\u043b\u0430\u0441\u0442\u044c, \u0422\u0435\u043a\u0441\u0442\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0438, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.5", "", 13),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 14),
        },
        "Table": {
            "OnEditEnd": ("\u041f\u0440\u0438\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0438\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u043e\u0432\u0430\u044f\u0421\u0442\u0440\u043e\u043a\u0430, \u041e\u0442\u043c\u0435\u043d\u0430\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "", "", 0),
            "DragCheck": ("\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0421\u0442\u0440\u043e\u043a\u0430, \u041f\u043e\u043b\u0435", "", "", 1),
            "ValueChoice": ("\u0412\u044b\u0431\u043e\u0440\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 2),
            "Selection": ("\u0412\u044b\u0431\u043e\u0440", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u0430\u044f\u0421\u0442\u0440\u043e\u043a\u0430, \u041f\u043e\u043b\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 3),
            "OnSelectedRowsSetChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438\u0421\u043e\u0441\u0442\u0430\u0432\u0430\u0412\u044b\u0434\u0435\u043b\u0435\u043d\u043d\u044b\u0445\u0421\u0442\u0440\u043e\u043a", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "8.5", "", 4),
            "BeforeAddRow": ("\u041f\u0435\u0440\u0435\u0434\u041d\u0430\u0447\u0430\u043b\u043e\u043c\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0442\u043a\u0430\u0437, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u0420\u043e\u0434\u0438\u0442\u0435\u043b\u044c, \u042d\u0442\u043e\u0413\u0440\u0443\u043f\u043f\u0430, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440", "", "", 5),
            "OnCurrentParentChange": ("\u041f\u0440\u0438\u0421\u043c\u0435\u043d\u0435\u0422\u0435\u043a\u0443\u0449\u0435\u0433\u043e\u0420\u043e\u0434\u0438\u0442\u0435\u043b\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 6),
            "BeforeDeleteRow": ("\u041f\u0435\u0440\u0435\u0434\u0423\u0434\u0430\u043b\u0435\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0442\u043a\u0430\u0437", "", "", 7),
            "OnLoadUserSettingsAtServer": ("\u041f\u0440\u0438\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0435\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438, \u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u044e\u0442\u0441\u044f\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u044b\u0435\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "DynamicList", 8),
            "URLListGetProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u0421\u043f\u0438\u0441\u043a\u0430\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u044b\u0445\u0421\u0441\u044b\u043b\u043e\u043a", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u043f\u0438\u0441\u043e\u043a\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u044b\u0445\u0421\u0441\u044b\u043b\u043e\u043a, \u041a\u043b\u044e\u0447\u041f\u043e\u0423\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e", "8.3.23", "DynamicList", 9),
            "BeforeEditEnd": ("\u041f\u0435\u0440\u0435\u0434\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u043c\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u043e\u0432\u0430\u044f\u0421\u0442\u0440\u043e\u043a\u0430, \u041e\u0442\u043c\u0435\u043d\u0430\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f, \u041e\u0442\u043a\u0430\u0437", "", "", 10),
            "OnActivateRow": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u0421\u0442\u0440\u043e\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 11),
            "URLGetProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u044f\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u043e\u0439\u0421\u0441\u044b\u043b\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043b\u044e\u0447, \u041f\u0440\u0435\u0434\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u0438\u0435, \u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u043e\u043d\u043d\u0430\u044f\u0421\u0441\u044b\u043b\u043a\u0430, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "8.3.23", "DynamicList", 12),
            "DragStart": ("\u041d\u0430\u0447\u0430\u043b\u043e\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435", "", "", 13),
            "OnActivateField": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u041f\u043e\u043b\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 14),
            "BeforeExpand": ("\u041f\u0435\u0440\u0435\u0434\u0420\u0430\u0437\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0440\u043e\u043a\u0430, \u041e\u0442\u043a\u0430\u0437", "", "", 15),
            "Drag": ("\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430, \u0421\u0442\u0440\u043e\u043a\u0430, \u041f\u043e\u043b\u0435", "", "", 16),
            "ChoiceProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0412\u044b\u0431\u043e\u0440\u0430", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0412\u044b\u0431\u0440\u0430\u043d\u043d\u043e\u0435\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 17),
            "OnGetDataAtServer": ("\u041f\u0440\u0438\u041f\u043e\u043b\u0443\u0447\u0435\u043d\u0438\u0438\u0414\u0430\u043d\u043d\u044b\u0445\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435\u0411\u0435\u0437\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u0430", "\u0418\u043c\u044f\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u0430, \u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438, \u0421\u0442\u0440\u043e\u043a\u0438", "", "DynamicList", 18),
            "OnSaveUserSettingsAtServer": ("\u041f\u0440\u0438\u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u0438\u0438\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "DynamicList", 19),
            "BeforeCollapse": ("\u041f\u0435\u0440\u0435\u0434\u0421\u0432\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435\u043c", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0440\u043e\u043a\u0430, \u041e\u0442\u043a\u0430\u0437", "", "", 20),
            "BeforeRowChange": ("\u041f\u0435\u0440\u0435\u0434\u041d\u0430\u0447\u0430\u043b\u043e\u043c\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041e\u0442\u043a\u0430\u0437", "", "", 21),
            "OnStartEdit": ("\u041f\u0440\u0438\u041d\u0430\u0447\u0430\u043b\u0435\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u043e\u0432\u0430\u044f\u0421\u0442\u0440\u043e\u043a\u0430, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435", "", "", 22),
            "BeforeLoadUserSettingsAtServer": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u043e\u0439\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438, \u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u044e\u0442\u0441\u044f\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u044b\u0435\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "", "DynamicList", 23),
            "OnHover": ("\u041f\u0440\u0438\u041d\u0430\u0432\u0435\u0434\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0421\u0442\u0440\u043e\u043a\u0430, \u041f\u043e\u043b\u0435", "8.5", "", 24),
            "DragEnd": ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041f\u0430\u0440\u0430\u043c\u0435\u0442\u0440\u044b\u041f\u0435\u0440\u0435\u0442\u0430\u0441\u043a\u0438\u0432\u0430\u043d\u0438\u044f, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 25),
            "NewWriteProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0417\u0430\u043f\u0438\u0441\u0438\u041d\u043e\u0432\u043e\u0433\u043e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u041d\u043e\u0432\u044b\u0439\u041e\u0431\u044a\u0435\u043a\u0442, \u0418\u0441\u0442\u043e\u0447\u043d\u0438\u043a, \u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "", 26),
            "AfterDeleteRow": ("\u041f\u043e\u0441\u043b\u0435\u0423\u0434\u0430\u043b\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 27),
            "OnUpdateUserSettingSetAtServer": ("\u041f\u0440\u0438\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0438\u0421\u043e\u0441\u0442\u0430\u0432\u0430\u041f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044c\u0441\u043a\u0438\u0445\u041d\u0430\u0441\u0442\u0440\u043e\u0435\u043a\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u041d\u0430\u0421\u0435\u0440\u0432\u0435\u0440\u0435", "\u0421\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430", "", "DynamicList", 28),
            "OnActivateCell": ("\u041f\u0440\u0438\u0410\u043a\u0442\u0438\u0432\u0438\u0437\u0430\u0446\u0438\u0438\u042f\u0447\u0435\u0439\u043a\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 29),
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 30),
            "RefreshRequestProcessing": ("\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430\u0417\u0430\u043f\u0440\u043e\u0441\u0430\u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u044f", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "", "", "", 31),
        },
        "TextDocumentField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
            "BeforePrint": ("\u041f\u0435\u0440\u0435\u0434\u041f\u0435\u0447\u0430\u0442\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u0414\u0438\u0430\u043b\u043e\u0433\u041f\u0435\u0447\u0430\u0442\u0438, \u041e\u0442\u043a\u0430\u0437", "", "", 1),
            "BeforeWrite": ("\u041f\u0435\u0440\u0435\u0434\u0417\u0430\u043f\u0438\u0441\u044c\u044e", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442, \u041a\u043e\u043f\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435, \u041e\u0442\u043a\u0430\u0437", "", "", 2),
            "AfterWrite": ("\u041f\u043e\u0441\u043b\u0435\u0417\u0430\u043f\u0438\u0441\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 3),
        },
        "TrackBarField": {
            "OnChange": ("\u041f\u0440\u0438\u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0438", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "", "", 0),
        },
        "UsualGroup": {
            "Click": ("\u041d\u0430\u0436\u0430\u0442\u0438\u0435", "\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435", "\u042d\u043b\u0435\u043c\u0435\u043d\u0442", "8.5", "", 0),
        },
    }


# Form event order of the owners whose order differs from the catalog positions
def get_form_event_order():
    return {
        "Document": ["AfterWrite", "BeforeReopenFromOtherServer", "ValueChoice", "OnReopenFromOtherServer", "OnSaveDataInSettingsAtServer", "ChoiceProcessing", "AfterWriteAtServer", "OnPasteFromClipboard", "NotificationProcessing", "OnReadAtServer", "NewWriteProcessing", "OnOpen", "URLListGetProcessing", "BeforeClose", "ExternalEvent", "CollaborationSystemUsersAutoComplete", "URLGetProcessing", "OnReopen", "OnLoadDataFromSettingsAtServer", "BeforeWrite", "BeforeWriteAtServer", "NavigationProcessing", "OnCreateAtServer", "CollaborationSystemUsersChoiceFormGetProcessing", "ActivationProcessing", "OnChangeDisplaySettings", "OnWriteAtServer", "OnClose", "OnMainServerAvailabilityChange", "URLProcessing", "FillCheckProcessingAtServer", "BeforeLoadDataFromSettingsAtServer", "AddInDetachmentOnError"],
    }
# --- конец каталога событий формы ---
EVENT_CATALOG = get_form_event_catalog()
FORM_EVENT_ORDER = get_form_event_order()
def detect_format_version(d):
    while d:
        # Автономная внешняя обработка/отчёт: своего Configuration.xml у неё нет, версию несёт
        # корень самой обработки. Без этого форма и макет внутри обработки 2.21 писались бы 2.17.
        ext_path = d + ".xml"
        if os.path.isfile(ext_path):
            with open(ext_path, "r", encoding="utf-8-sig") as f:
                ext_head = f.read(2000)
            if re.search(r'<(ExternalDataProcessor|ExternalReport)[ >]', ext_head):
                m = re.search(r'<MetaDataObject[^>]+version="(\d+\.\d+)"', ext_head)
                if m:
                    return m.group(1)
        cfg_path = os.path.join(d, "Configuration.xml")
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                head = f.read(2000)
            m = re.search(r'<MetaDataObject[^>]+version="(\d+\.\d+)"', head)
            if m:
                return m.group(1)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return "2.17"


# Form format version: an event of a newer platform in an older-format form gets a warning.
# No version attribute — as in form-compile: from the configuration, else 2.17.
_format_version = root.get('version') or detect_format_version(os.path.dirname(resolved_form_path))


def get_event_entry(xml_tag, event_name):
    if not xml_tag or xml_tag not in EVENT_CATALOG:
        return None
    return EVENT_CATALOG[xml_tag].get(event_name)


# Расстояние Левенштейна — для подсказки к неизвестному событию.
def get_edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[len(b)]


# Подсказка к неизвестному событию: ближайшие по написанию события вида элемента и виды, у которых такое событие есть.
def get_event_hint(xml_tag, name):
    parts = []
    evs = EVENT_CATALOG.get(xml_tag)
    if evs:
        lim = max(2, len(name) // 3)
        near = sorted('{:03d}|{}'.format(d, k) for k in evs
                      for d in [get_edit_distance(name.lower(), k.lower())] if d <= lim)
        if near:
            parts.append('Did you mean: ' + ', '.join(x.split('|')[1] for x in near[:3]) + '?')
    tags = sorted(t for t in EVENT_CATALOG if t != xml_tag and get_event_entry(t, name) is not None)
    if tags:
        parts.append(f"'{name}' is an event of: {', '.join(tags)}.")
    return ' '.join(parts)


# Позиция события в <Events>: платформа пишет события в порядке каталога (у формы — в порядке владельца,
# если он у владельца свой), внутри события — Before, затем After. Событие вне каталога — после известных.
def get_event_rank(xml_tag, name, call_type=''):
    ct = {'After': 1, 'Override': 2}.get(call_type or '', 0)
    pos = 2 ** 31 - 1
    own = FORM_EVENT_ORDER.get(_form_owner) if xml_tag == 'Form' and _form_owner else None
    if own is not None:
        if name in own:
            pos = own.index(name)
    else:
        e = get_event_entry(xml_tag, name)
        if e:
            pos = e[5]
    return pos * 4 + ct

def test_event_pairs(pairs, xml_tag, element_name, source=''):
    what = 'the form' if xml_tag == 'Form' else f"{xml_tag} '{element_name}'"
    evs = EVENT_CATALOG.get(xml_tag)
    for ev, _, _ in pairs:
        ev = str(ev)
        entry = get_event_entry(xml_tag, ev) if evs else None
        if not entry:
            # сводкой перед записью формы (report_unknown_events): модель исправит все сразу
            _unknown_events.append({'tag': xml_tag, 'name': element_name, 'ev': ev, 'noEvents': not evs})
            continue
        since = entry[3]
        if since and format_rank(_format_version) < PLATFORM_FORMAT_RANK.get(since, 0):
            print(f"[WARN] Event '{ev}' of {what} exists since platform {since} — earlier platforms drop it on load")
        only = entry[4]
        if only and xml_tag == 'Form':
            if _form_owner and _form_owner not in [x.strip() for x in only.split(',')]:
                print(f"[WARN] Event '{ev}' of {what} exists only for forms of {only} (this form: {_form_owner}) — the platform drops it on load")
        elif only and source and source.lower() != only.lower():
            print(f"[WARN] Event '{ev}' of {what} exists only for a table bound to {only} (bound to {source}) — the platform drops it on load")

# Владелец формы по типу основного реквизита — как в ограничениях каталога событий ("" — не определить
# или вид не замерен: события формы по владельцу тогда не сверяются).
_FORM_OWNER_KINDS = {
    'DataProcessorObject': 'DataProcessor', 'ExternalDataProcessorObject': 'DataProcessor',
    'ReportObject': 'Report', 'ExternalReportObject': 'Report', 'DocumentObject': 'Document',
    'CatalogObject': 'Catalog', 'ChartOfCharacteristicTypesObject': 'ChartOfCharacteristicTypes',
    'ExchangePlanObject': 'ExchangePlan', 'ChartOfAccountsObject': 'ChartOfAccounts',
    'ChartOfCalculationTypesObject': 'ChartOfCalculationTypes',
    'BusinessProcessObject': 'BusinessProcess', 'TaskObject': 'Task',
    'InformationRegisterRecordManager': 'InformationRegisterRecord',
    'InformationRegisterRecordSet': 'InformationRegisterRecordSet', 'ConstantsSet': 'Constants',
    'DynamicList': 'List',
}

# Сводка неизвестных событий за запуск — одним блоком перед записью формы. Формы ветки 8.3 — ошибка (форма не
# пишется), 8.5 — предупреждение. Перечень событий вида — только если подсказать нечего, один раз на вид.
def report_unknown_events():
    if not _unknown_events:
        return
    # одно событие у нескольких элементов вида — одной строкой (одна и та же опечатка — одно исправление)
    groups = {}
    for u in _unknown_events:
        g = groups.setdefault((u['tag'], u['ev']), {'u': u, 'names': []})
        if u['name'] and u['name'] not in g['names']:
            g['names'].append(u['name'])
    lines, known_tags = [], []
    for g in groups.values():
        u = g['u']
        where = 'the form' if u['tag'] == 'Form' else f"{u['tag']} " + ', '.join(f"'{n}'" for n in g['names'])
        hint = get_event_hint(u['tag'], u['ev'])
        line = f"  '{u['ev']}' for {where}"
        if u['noEvents']:
            line += f" — {u['tag']} has no events." + (f" {hint}" if hint else '')
        elif hint:
            line += f" — {hint}"
        elif u['tag'] not in known_tags:
            known_tags.append(u['tag'])
        lines.append(line)
    for t in known_tags:
        lines.append(f"  Events of {t}: {', '.join(sorted(EVENT_CATALOG[t]))}")
    if format_rank(_format_version) <= EVENT_CATALOG_CLOSED_RANK:
        print('[ERROR] Unknown events — the platform drops them on load; the form is not written:\n' + '\n'.join(lines), file=sys.stderr)
        sys.exit(1)
    print('[WARN] Unknown events — the platform drops them on load (8.5 builds may add events):\n' + '\n'.join(lines))


def get_form_owner_kind(type_str):
    t = re.sub(r'^\w+:(?=\w)', '', str(type_str or ''))
    if t.lower() == 'settingscomposer':
        return 'SettingsComposer'
    k = t.split('.')[0].lower()
    return next((v for n, v in _FORM_OWNER_KINDS.items() if n.lower() == k), '')


# Владелец формы — по основному реквизиту в Form.xml. Считается перед сверкой событий формы:
# реквизиты правятся раньше событий, и основной реквизит мог появиться или смениться в этом же вызове.
_form_owner = ''


def update_form_owner():
    global _form_owner
    _form_owner = ''
    for _a in root.findall('f:Attributes/f:Attribute', NS):
        _ma = _a.find('f:MainAttribute', NS)
        if _ma is not None and (_ma.text or '').strip() == 'true':
            _tn = _a.find('f:Type/v8:Type', NS)
            if _tn is not None:
                _form_owner = get_form_owner_kind(_tn.text)
            break


def warn_events_ignored(el, xml_tag, element_name):
    events = el.get('events')
    on = el.get('on')
    lst = list(on if isinstance(on, list) else ([] if on is None else [on]))
    if isinstance(events, list):
        names, lst = [], list(events) + lst
    elif isinstance(events, dict):
        names = list(events.keys())
    else:
        names = [str(events)] if events else []
    for evt in lst:
        if evt is not None:
            names.append(str(evt.get('event', '')) if isinstance(evt, dict) else str(evt))
    if names:
        print(f"[WARN] {xml_tag} '{element_name}' has no events — ignored: {', '.join(names)}")


# First XML format version of the platform where a catalog event appeared.
PLATFORM_FORMAT_RANK = {"8.3.20": 213, "8.3.23": 216, "8.3.24": 217, "8.3.25": 218, "8.3.26": 219, "8.3.27": 220, "8.5": 221}
# Каталог событий полон по формат 2.20 включительно (ветка 8.3 закрыта): неизвестное событие — ошибка; выше — предупреждение
EVENT_CATALOG_CLOSED_RANK = 220
_unknown_events = []

# --- Заготовки обработчиков в модуле формы ---
# Привязки, которые затронул запуск, собираются в _handler_bindings; после записи Form.xml
# update_form_module дописывает в модуль процедуры, которых там ещё нет, — в области по стандарту БСП.
_handler_bindings = []
# таблица, колонки которой сейчас эмитятся
_handler_table = {'name': ''}


# kind: form | element | command; table — таблица, внутри которой элемент (область «…ТаблицыФормы<Имя>»).
# Одно имя на несколько событий — одна процедура: сигнатуру даёт первая привязка.
def register_handler(handler, kind, xml_tag='', event_name='', table=''):
    if not handler:
        return
    for b in _handler_bindings:
        if b['handler'].lower() == handler.lower():
            return
    _handler_bindings.append({'handler': handler, 'kind': kind, 'xmlTag': xml_tag, 'eventName': event_name, 'table': table or ''})


# Пустой модуль формы. Табличных областей нет: имя таблицы при создании формы неизвестно.
def get_form_module_template():
    out = []
    for r in ('\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u0424\u043e\u0440\u043c\u044b',
              '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0428\u0430\u043f\u043a\u0438\u0424\u043e\u0440\u043c\u044b',
              '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u041a\u043e\u043c\u0430\u043d\u0434\u0424\u043e\u0440\u043c\u044b',
              '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u041e\u043f\u043e\u0432\u0435\u0449\u0435\u043d\u0438\u0439',
              '\u0421\u043b\u0443\u0436\u0435\u0431\u043d\u044b\u0435\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b\u0418\u0424\u0443\u043d\u043a\u0446\u0438\u0438'):
        if out:
            out.append('')
        out += [f'#\u041e\u0431\u043b\u0430\u0441\u0442\u044c {r}', '', '#\u041a\u043e\u043d\u0435\u0446\u041e\u0431\u043b\u0430\u0441\u0442\u0438']
    return out


# Процедуры и функции модуля (имя, первая и последняя строка; первая — с аннотациями над заголовком)
# и области (имя, строки #Область и #КонецОбласти, вложенность). Строки нумеруются с 1.
# Заголовок — только в начале строки: продолжение литерала («|…») и комментарий заголовком не станут.
def get_module_outline(lines):
    procs, regions, opened = [], [], []
    cur = None
    for i, l in enumerate(lines):
        if cur is not None:
            # \u043a\u043e\u043d\u0435\u0446 \u043f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b \u2014 \u0432 \u043d\u0430\u0447\u0430\u043b\u0435 \u0441\u0442\u0440\u043e\u043a\u0438 \u0438\u043b\u0438 \u043f\u043e\u0441\u043b\u0435 \u00ab;\u00bb (`\u0412\u043e\u0437\u0432\u0440\u0430\u0442 \u0425;\u041a\u043e\u043d\u0435\u0446\u0424\u0443\u043d\u043a\u0446\u0438\u0438`)
            if re.search(r'(^|;)\s*(\u041a\u043e\u043d\u0435\u0446\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b|\u041a\u043e\u043d\u0435\u0446\u0424\u0443\u043d\u043a\u0446\u0438\u0438|EndProcedure|EndFunction)(?!\w)', l, re.I):
                cur['end'] = i + 1
                procs.append(cur)
                cur = None
            continue
        m = re.match(r'^\s*(?:(?:\u0410\u0441\u0438\u043d\u0445|Async)\s+)?(?:\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u0430|\u0424\u0443\u043d\u043a\u0446\u0438\u044f|Procedure|Function)\s+(\w+)\s*\(', l, re.I)
        if m:
            s = i
            while s > 0 and re.match(r'^\s*&', lines[s - 1]):
                s -= 1
            cur = {'name': m.group(1), 'start': s + 1, 'end': i + 1}
            continue
        m = re.match(r'^\s*#(?:\u041e\u0431\u043b\u0430\u0441\u0442\u044c|Region)\s+(\S+)', l, re.I)
        if m:
            opened.append({'name': m.group(1), 'start': i + 1, 'end': 0, 'depth': len(opened)})
            continue
        if re.match(r'^\s*#(\u041a\u043e\u043d\u0435\u0446\u041e\u0431\u043b\u0430\u0441\u0442\u0438|EndRegion)(?!\w)', l, re.I) and opened:
            r = opened.pop()
            r['end'] = i + 1
            regions.append(r)
    return {'procs': procs, 'regions': regions}


# Разметка модуля по коду без литералов и комментариев: «;КонецПроцедуры» в строке не закроет процедуру.
def get_module_code_outline(lines):
    return get_module_outline(get_bsl_scan('\n'.join(lines))['Code'])


# Параметры обработчика события по версии формата формы: строка — одна сигнатура для всех платформ;
# кортеж ("8.3.20", "А, Б", "8.3.23", "А, Б, В") — сигнатура с указанной платформы (по возрастанию).
# Формат формы не определён — новейшая сигнатура.
def get_event_params(entry):
    p = entry[2]
    if not isinstance(p, (list, tuple)):
        return p
    rank = format_rank(_format_version)
    res = p[1]
    for i in range(0, len(p), 2):
        since = PLATFORM_FORMAT_RANK.get(p[i])
        if since is None:
            continue
        if rank == 0 or rank >= since:
            res = p[i + 1]
    return res


# Текст заготовки: директива и параметры — из каталога событий, у команды — (Команда) на клиенте.
# None — событие вне каталога, сигнатура неизвестна.
def get_handler_stub(b):
    if b['kind'] == 'command':
        directive, params = '\u041d\u0430\u041a\u043b\u0438\u0435\u043d\u0442\u0435', '\u041a\u043e\u043c\u0430\u043d\u0434\u0430'
    else:
        entry = get_event_entry(b['xmlTag'], b['eventName'])
        if not entry:
            return None
        directive, params = entry[1], get_event_params(entry)
    return [f'&{directive}', f"\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u0430 {b['handler']}({params})", '\t// \u0412\u0441\u0442\u0430\u0432\u0438\u0442\u044c \u0441\u043e\u0434\u0435\u0440\u0436\u0438\u043c\u043e\u0435 \u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0430.', '\u041a\u043e\u043d\u0435\u0446\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b']


# Порядок областей модуля формы по стандарту (типовые): куда встаёт новая область.
def get_region_rank(name):
    n = name.lower()
    if n == '\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435\u043f\u0435\u0440\u0435\u043c\u0435\u043d\u043d\u044b\u0445':
        return 0
    if n == '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u0444\u043e\u0440\u043c\u044b':
        return 1
    if n in ('\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u044d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0448\u0430\u043f\u043a\u0438\u0444\u043e\u0440\u043c\u044b', '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u044d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0444\u043e\u0440\u043c\u044b'):
        return 2
    if n.startswith('\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u044d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0442\u0430\u0431\u043b\u0438\u0446\u044b\u0444\u043e\u0440\u043c\u044b'):
        return 3
    if n == '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u043a\u043e\u043c\u0430\u043d\u0434\u0444\u043e\u0440\u043c\u044b':
        return 4
    if n == '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u043e\u043f\u043e\u0432\u0435\u0449\u0435\u043d\u0438\u0439':
        return 5
    if n == '\u0441\u043b\u0443\u0436\u0435\u0431\u043d\u044b\u0435\u043f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b\u0438\u0444\u0443\u043d\u043a\u0446\u0438\u0438':
        return 6
    return -1


# Область для привязки. Общая область элементов (без «шапки») — для всех элементов, и табличных тоже:
# модуль уже так устроен.
def get_handler_region_name(b, regions):
    if b['kind'] == 'form':
        return '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u0424\u043e\u0440\u043c\u044b'
    if b['kind'] == 'command':
        return '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u041a\u043e\u043c\u0430\u043d\u0434\u0424\u043e\u0440\u043c\u044b'
    has = {r['name'].lower() for r in regions}
    # своя область таблицы, если она уже есть, — важнее общей
    if b['table'] and f"\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0422\u0430\u0431\u043b\u0438\u0446\u044b\u0424\u043e\u0440\u043c\u044b{b['table']}".lower() in has:
        return f"\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0422\u0430\u0431\u043b\u0438\u0446\u044b\u0424\u043e\u0440\u043c\u044b{b['table']}"
    if '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u044d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0444\u043e\u0440\u043c\u044b' in has and '\u043e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0441\u043e\u0431\u044b\u0442\u0438\u0439\u044d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0448\u0430\u043f\u043a\u0438\u0444\u043e\u0440\u043c\u044b' not in has:
        return '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0424\u043e\u0440\u043c\u044b'
    if b['table']:
        return f"\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0422\u0430\u0431\u043b\u0438\u0446\u044b\u0424\u043e\u0440\u043c\u044b{b['table']}"
    return '\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u0447\u0438\u043a\u0438\u0421\u043e\u0431\u044b\u0442\u0438\u0439\u042d\u043b\u0435\u043c\u0435\u043d\u0442\u043e\u0432\u0428\u0430\u043f\u043a\u0438\u0424\u043e\u0440\u043c\u044b'


# Вставить заготовку в модуль (список строк): в конец своей области, нет области — создать её на месте
# по порядку областей, нет областей вообще — в конец модуля. Отделяется одной пустой строкой.
def add_stub_to_module(lines, stub, b):
    outline = get_module_code_outline(lines)
    if not outline['regions']:
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append('')
        lines.extend(stub)
        return
    name = get_handler_region_name(b, outline['regions'])
    target = None
    for r in outline['regions']:
        if r['name'].lower() == name.lower() and (target is None or r['start'] < target['start']):
            target = r
    if target is not None:
        # перед #КонецОбласти, сняв пустые строки над ним
        k = target['end'] - 1
        while k - 1 > target['start'] - 1 and not lines[k - 1].strip():
            k -= 1
            del lines[k]
        lines[k:k] = [''] + stub + ['']
        return
    block = [f'#\u041e\u0431\u043b\u0430\u0441\u0442\u044c {name}', ''] + stub + ['', '#\u041a\u043e\u043d\u0435\u0446\u041e\u0431\u043b\u0430\u0441\u0442\u0438']
    rank = get_region_rank(name)
    top = sorted([r for r in outline['regions'] if r['depth'] == 0], key=lambda r: r['start'])
    after = before = None
    for r in top:
        rr = get_region_rank(r['name'])
        if rr < 0:
            continue
        if rr <= rank:
            after = r
        elif before is None:
            before = r
    if after is not None:
        lines[after['end']:after['end']] = [''] + block
        return
    if before is not None:
        lines[before['start'] - 1:before['start'] - 1] = block + ['']
        return
    while lines and not lines[-1].strip():
        lines.pop()
    lines.extend([''] + block)


# Дописать в модуль формы процедуры для привязок, которых в нём нет. Модуль — <каталог Form.xml>/Form/Module.bsl;
# нет модуля — создаётся из шаблона, но только в раскладке выгрузки (Form.xml в каталоге Ext).
# Кодировка и переводы строк существующего модуля сохраняются; новый — UTF-8 с BOM, CRLF, как у form-add.
# Возвращает строки отчёта: что добавлено, что уже было, с диапазонами строк по итоговому тексту.
def update_form_module(form_xml_path, shown_form_path):
    if not _handler_bindings:
        return []
    xml_dir = os.path.dirname(form_xml_path)
    path = os.path.join(xml_dir, 'Form', 'Module.bsl')
    # путь для вывода — в том же виде, что путь к Form.xml в выводе навыка
    sep = '\\' if ('\\' in shown_form_path and '/' not in shown_form_path) else '/'
    shown = re.sub(r'[^\\/]+$', '', shown_form_path) + f'Form{sep}Module.bsl'
    created = False
    if os.path.exists(path):
        with open(path, 'rb') as f:
            raw = f.read()
        bom = raw.startswith(b'\xef\xbb\xbf')
        # строго: модуль не в UTF-8 перезапись испортила бы — такой не трогаем
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            return [f'[WARN] Form module is not UTF-8: {shown} — handler stubs not created']
        if bom:
            text = text[1:]
        eol = '\r\n' if ('\r\n' in text or '\n' not in text) else '\n'
        norm = text.replace('\r\n', '\n')
        # сколько переводов строк в конце — столько и запишем: модуль не должен меняться вне вставок
        tail = len(norm) - len(norm.rstrip('\n'))
        src = norm.rstrip('\n').split('\n')
        if not text.strip():
            src = get_form_module_template()
    elif os.path.basename(xml_dir).lower() == 'ext':
        created, bom, eol, tail = True, True, '\r\n', 0
        src = get_form_module_template()
    else:
        return [f'[WARN] Form module not found: {shown} \u2014 handler stubs not created']
    lines = list(src)
    status = {}
    changed = False
    for b in _handler_bindings:
        key = b['handler'].lower()
        outline = get_module_code_outline(lines)
        if any(p['name'].lower() == key for p in outline['procs']):
            status[key] = 'exists'
            continue
        stub = get_handler_stub(b)
        if stub is None:
            status[key] = f"not added: no signature known for event '{b['eventName']}' of {b['xmlTag']}"
            continue
        add_stub_to_module(lines, stub, b)
        status[key] = 'added'
        changed = True
    if changed or created:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        out = eol.join(lines) + eol * tail
        with open(path, 'wb') as f:
            f.write((('\ufeff' if bom else '') + out).encode('utf-8'))
    outline = get_module_code_outline(lines)
    # \u0432 \u043f\u043e\u0440\u044f\u0434\u043a\u0435 \u0441\u0442\u0440\u043e\u043a \u043c\u043e\u0434\u0443\u043b\u044f; \u043d\u0435 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u043d\u044b\u0435 \u2014 \u0432 \u043a\u043e\u043d\u0446\u0435
    rows = []
    for b in _handler_bindings:
        key = b['handler'].lower()
        st = status[key]
        p = next((x for x in outline['procs'] if x['name'].lower() == key), None)
        if st == 'added':
            rows.append((p['start'], len(rows), f"  + {b['handler']} \u2014 empty stub added, lines {p['start']}-{p['end']}"))
        elif st == 'exists':
            rows.append((p['start'], len(rows), f"  = {b['handler']} \u2014 exists, lines {p['start']}-{p['end']}"))
        else:
            rows.append((sys.maxsize, len(rows), f"  ? {b['handler']} \u2014 {st}"))
    report = [f'Handlers ({shown}, module created):' if created else f'Handlers ({shown}):']
    report += [r[2] for r in sorted(rows)]
    return report


def format_rank(ver):
    """"2.20" → 220, "2.9" → 209. Строковое сравнение неверно ("2.9" > "2.17")."""
    m = re.match(r'^(\d+)\.(\d+)$', ver or '')
    return int(m.group(1)) * 100 + int(m.group(2)) if m else 0


# Type of the form attribute the table is bound to ('' — undetermined: no path or no such attribute).
def get_table_source(el):
    if el.get('_dynList'):
        return 'DynamicList'
    return get_data_path_source(str(el.get('path') or ''))


def get_data_path_source(path):
    root_name = path.split('.')[0]
    if not root_name:
        return ''
    for a in root.findall("f:Attributes/f:Attribute", NS):
        if (a.get('name') or '').lower() == root_name.lower():
            t = a.find("f:Type/v8:Type", NS)
            return re.sub(r'^[^:]*:', '', t.text or '') if t is not None else ''
    return ''


KNOWN_KEYS = {
    "group", "columnGroup", "buttonGroup", "input", "check", "radio", "label", "labelField", "table", "pages", "page",
    "button", "picture", "picField", "calendar", "cmdBar", "popup",
    "showInHeader",
    "radioButtonType", "choiceList", "columnsCount", "checkBoxType", "editMode",
    "name", "path", "title", "tooltip", "tooltipRepresentation", "extendedTooltip",
    "visible", "hidden", "enabled", "disabled", "readOnly", "userVisible",
    "events", "on", "handlers",
    "selectionMode", "showCurrentDate", "widthInMonths", "heightInMonths", "showMonthsPanel",
    "titleLocation", "representation", "width", "height",
    "horizontalStretch", "verticalStretch", "autoMaxWidth", "autoMaxHeight",
    "maxWidth", "maxHeight",
    "groupHorizontalAlign", "groupVerticalAlign", "horizontalAlign",
    "multiLine", "passwordMode", "choiceButton", "clearButton",
    "spinButton", "dropListButton", "markIncomplete", "skipOnInput", "inputHint",
    "textEdit", "choiceList",
    "wrap", "openButton", "listChoiceMode", "showInHeader", "showInFooter",
    "extendedEditMultipleValues", "chooseType", "autoCellHeight",
    "choiceButtonRepresentation", "footerHorizontalAlign", "headerHorizontalAlign",
    "headerDataPath", "headerFormat", "currentRowUse",
    "format", "editFormat", "choiceParameters", "choiceParameterLinks", "typeLink",
    "hyperlink", "formatted",
    "collapsedTitle", "showTitle", "united", "collapsed", "behavior",
    "children", "columns",
    "changeRowSet", "changeRowOrder", "autoInsertNewRow", "rowFilter", "header", "footer",
    "commandBarLocation", "searchStringLocation", "viewStatusLocation", "searchControlLocation",
    "excludedCommands",
    "pagesRepresentation",
    "type", "command", "commandName", "stdCommand", "parameter", "defaultButton", "locationInCommandBar", "displayImportance",
    "commandBar", "contextMenu", "commandSource",
    "src", "valuesPicture", "loadTransparent", "headerPicture", "footerPicture",
    "autofill",
    "choiceMode", "initialTreeView", "enableDrag", "enableStartDrag",
    "rowSelectionMode", "verticalLines", "horizontalLines",
    "rowPictureDataPath", "tableAutofill", "heightInTableRows",
    "multipleChoice", "searchOnInput", "shortcut",
    # dynamic-list table block
    "defaultItem", "useAlternationRowColor", "fileDragMode", "autoRefresh",
    "autoRefreshPeriod", "choiceFoldersAndItems", "restoreCurrentRow", "showRoot",
    "allowRootChoice", "updateOnDataChange", "allowGettingCurrentRowURL",
    "userSettingsGroup", "rowsPicture",
    # AutoCommandBar-маркер (autofill heuristic) на элементе/таблице
    "autoCmdBar",
    # дополнения командной панели таблицы (тип-ключи + свойства)
    "searchString", "viewStatus", "searchControl", "source", "horizontalLocation", "additions",
    # generic-скаляры (pass-through)
    "verticalAlign", "throughAlign", "enableContentChange", "pictureSize", "titleHeight",
    "childItemsWidth", "showLeftMargin", "cellHyperlink", "viewMode", "verticalScrollBar",
    "rowInputMode", "mask", "createButton", "fixingInTable", "verticalSpacing",
    # InputField choice-скаляры
    "choiceListButton", "quickChoice", "autoChoiceIncomplete",
    "choiceForm", "choiceHistoryOnInput", "footerDataPath", "minValue", "maxValue",
    # Button — пометка toggle-кнопки
    "checked",
    # спец-поля (документ/датчик/диаграмма) — тип-ключи + типоспец. скаляры
    "spreadsheet", "html", "textDoc", "formattedDoc", "progressBar", "trackBar",
    "chart", "ganttChart", "graphicalSchema", "planner", "periodField", "dendrogram", "ganttTable",
    "showPercent", "largeStep", "markingStep", "step",
    "horizontalScrollBar", "viewScalingMode", "output", "selectionShowMode", "protection",
    "edit", "showGrid", "showGroups", "showHeaders", "showRowAndColumnNames", "showCellNames",
    "pointerType", "drawingSelectionShowMode", "warningOnEditRepresentation", "markingAppearance",
    # report-form контекст (generic-скаляры элементов)
    "horizontalSpacing", "representationInContextMenu", "settingsNamedItemDetailedRepresentation",
    # хвост: высота элемента списка / ширина выпадающего списка / картинка кнопки выбора / прозрачный пиксель
    "itemHeight", "dropListWidth", "choiceButtonPicture", "transparentPixel",
    # хвост CI-форм: динамический заголовок / расширенное редактирование / высота таблицы
    "titleDataPath", "extendedEdit", "maxRowsCount", "autoMaxRowsCount", "heightControlVariant",
    "warningOnEdit", "nonselectedPictureText", "editTextUpdate", "footerText",
}

TYPE_KEYS = ["columnGroup", "buttonGroup", "pages", "page", "group", "input", "check", "radio", "label", "labelField", "table",
             "button", "calendar", "cmdBar", "popup", "searchString", "viewStatus", "searchControl", "picField", "picture",
             "spreadsheet", "html", "textDoc", "formattedDoc", "progressBar", "trackBar",
             "chart", "ganttChart", "graphicalSchema", "planner", "periodField", "dendrogram"]

ELEMENT_TYPE_SYNONYMS = {
    "commandBar": "cmdBar",
    "autoCommandBar": "autoCmdBar",
    "КоманднаяПанель": "cmdBar",
    "InputField": "input",
    "ПолеВвода": "input",
    "CheckBoxField": "check",
    "ПолеФлажка": "check",
    "RadioButtonField": "radio",
    "ПолеПереключателя": "radio",
    "radioButton": "radio",
    "PictureField": "picField",
    "ПолеКартинки": "picField",
    "LabelField": "labelField",
    "ПолеНадписи": "labelField",
    "CalendarField": "calendar",
    "ПолеКалендаря": "calendar",
    "LabelDecoration": "label",
    "Надпись": "label",
    "PictureDecoration": "picture",
    "Картинка": "picture",
    "UsualGroup": "group",
    "Группа": "group",
    "ОбычнаяГруппа": "group",
    "ColumnGroup": "columnGroup",
    "ГруппаКолонок": "columnGroup",
    "Pages": "pages",
    "ГруппаСтраниц": "pages",
    "Page": "page",
    "Страница": "page",
    "Table": "table",
    "Таблица": "table",
    "Button": "button",
    "Кнопка": "button",
    "Popup": "popup",
    "ВсплывающееМеню": "popup",
    # дополнения командной панели таблицы — forgiving: XML-тег/Type/рус.имя → канон
    "SearchStringAddition": "searchString",
    "SearchStringRepresentation": "searchString",
    "строкаПоиска": "searchString",
    "отображениеСтрокиПоиска": "searchString",
    "Отображение строки поиска": "searchString",
    "ViewStatusAddition": "viewStatus",
    "ViewStatusRepresentation": "viewStatus",
    "состояниеПросмотра": "viewStatus",
    "Состояние просмотра": "viewStatus",
    "SearchControlAddition": "searchControl",
    "SearchControl": "searchControl",
    "управлениеПоиском": "searchControl",
    "Управление поиском": "searchControl",
    # Спец-поля (документ/датчик) — XML-имя/рус. → канон
    "SpreadSheetDocumentField": "spreadsheet",
    "ПолеТабличногоДокумента": "spreadsheet",
    "HTMLDocumentField": "html",
    "ПолеHTMLДокумента": "html",
    "TextDocumentField": "textDoc",
    "ПолеТекстовогоДокумента": "textDoc",
    "FormattedDocumentField": "formattedDoc",
    "ПолеФорматированногоДокумента": "formattedDoc",
    "ProgressBarField": "progressBar",
    "ПолеИндикатора": "progressBar",
    "TrackBarField": "trackBar",
    "ПолеПолосыРегулирования": "trackBar",
    "ChartField": "chart",
    "ПолеДиаграммы": "chart",
    "GanttChartField": "ganttChart",
    "ПолеДиаграммыГанта": "ganttChart",
    "GraphicalSchemaField": "graphicalSchema",
    "ПолеГрафическойСхемы": "graphicalSchema",
    "PlannerField": "planner",
    "ПолеПланировщика": "planner",
    "PeriodField": "periodField",
    "ПолеПериода": "periodField",
    "DendrogramField": "dendrogram",
    "ПолеДендрограммы": "dendrogram",
}

STR_ONLY_TYPE_SYNONYMS = {"commandBar", "autoCommandBar", "КоманднаяПанель"}

PANEL_SYNONYMS = {
    'commandBar': ['commandBar', 'autoCommandBar', 'AutoCommandBar', 'autoCmdBar', 'cmdBar', 'КоманднаяПанель'],
    'contextMenu': ['contextMenu', 'ContextMenu', 'КонтекстноеМеню'],
}

REF_ROOT_SYNONYMS = {
    "Перечисление": "Enum",
    "Справочник": "Catalog",
    "Документ": "Document",
    "ПланСчетов": "ChartOfAccounts",
    "ПланВидовХарактеристик": "ChartOfCharacteristicTypes",
    "ПланВидовРасчета": "ChartOfCalculationTypes",
    "ПланВидовРасчёта": "ChartOfCalculationTypes",
    "ПланОбмена": "ExchangePlan",
    "БизнесПроцесс": "BusinessProcess",
    "Задача": "Task",
    "РегистрСведений": "InformationRegister",
    "РегистрНакопления": "AccumulationRegister",
    "РегистрБухгалтерии": "AccountingRegister",
    "РегистрРасчета": "CalculationRegister",
    "РегистрРасчёта": "CalculationRegister",
    "ЖурналДокументов": "DocumentJournal",
    "КритерийОтбора": "FilterCriterion",
}

ENUM_VALUE_SYNONYMS = {"EnumValue", "ЗначениеПеречисления"}


# Значение ссылки в dcscor:DesignTimeValue (отборы, параметры) — к виду Конфигуратора:
# "Enum.X.EnumValue.Y" / "Enum.X.Y" → "Перечисление.X.Y", "Catalog.X.EmptyRef" → "Справочник.X.ПустаяСсылка".
# Вид с сегментом EnumValue платформа не разрешает: сравнение с ним всегда ложно (замер 8.3.24).
DESIGN_TIME_REF_ROOTS = {
    "Enum": "Перечисление", "Catalog": "Справочник", "Document": "Документ", "ChartOfAccounts": "ПланСчетов",
    "ChartOfCharacteristicTypes": "ПланВидовХарактеристик", "ChartOfCalculationTypes": "ПланВидовРасчета",
    "ExchangePlan": "ПланОбмена", "BusinessProcess": "БизнесПроцесс", "Task": "Задача",
}


def normalize_design_time_value(v):
    parts = str(v).split('.')
    if len(parts) < 3:
        return str(v)
    # Сравнения без учёта регистра — как в PS-порте (ключи хэш-таблицы, -contains)
    parts[0] = next((v for k, v in DESIGN_TIME_REF_ROOTS.items() if k.lower() == parts[0].lower()), parts[0])
    if parts[0] == 'Перечисление' and len(parts) >= 4 and parts[2].lower() in {x.lower() for x in ENUM_VALUE_SYNONYMS}:
        parts = parts[:2] + parts[3:]
    if parts[-1] == 'EmptyRef':
        parts[-1] = 'ПустаяСсылка'
    return '.'.join(parts)

_FMT_MARKUP_RE = re.compile(r'</>|<\s*(?:link|b|i|u|s|color|colorStyle|bgColor|bgColorStyle|font|fontSize|fontStyle|img)(?:\s|>)', re.I)

COMPANION_STRUCT_KEYS = {
    'width', 'autoMaxWidth', 'maxWidth', 'height', 'autoMaxHeight', 'maxHeight', 'verticalAlign', 'titleHeight',
    'horizontalStretch', 'verticalStretch', 'horizontalAlign', 'groupHorizontalAlign', 'groupVerticalAlign',
    'visible', 'hidden', 'enabled', 'disabled', 'hyperlink', 'events', 'tooltip', 'displayImportance',
    'userVisible', 'skipOnInput', 'shortcut',
    'textColor', 'backColor', 'borderColor', 'font', 'border', 'цветтекста', 'цветфона', 'цветрамки', 'шрифт', 'рамка',
}
_LANG_CODE_RE = re.compile(r'^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$')

ADDITION_TYPE_MAP = {
    'searchString':  {'tag': 'SearchStringAddition',  'type': 'SearchStringRepresentation', 'suffix': 'СтрокаПоиска'},
    'viewStatus':    {'tag': 'ViewStatusAddition',    'type': 'ViewStatusRepresentation',   'suffix': 'СостояниеПросмотра'},
    'searchControl': {'tag': 'SearchControlAddition', 'type': 'SearchControl',               'suffix': 'УправлениеПоиском'},
}

ADDITION_KEY_SYNONYMS = {
    'searchString':  ['SearchStringAddition', 'SearchStringRepresentation', 'строкаПоиска', 'отображениеСтрокиПоиска'],
    'viewStatus':    ['ViewStatusAddition', 'ViewStatusRepresentation', 'состояниеПросмотра'],
    'searchControl': ['SearchControlAddition', 'SearchControl', 'управлениеПоиском'],
}

_current_table_name = {'name': None}

APPEARANCE_SPEC = {
    'titleTextColor':  ('TitleTextColor', 'color'),
    'titleBackColor':  ('TitleBackColor', 'color'),
    'titleFont':       ('TitleFont', 'font'),
    'footerTextColor': ('FooterTextColor', 'color'),
    'footerBackColor': ('FooterBackColor', 'color'),
    'footerFont':      ('FooterFont', 'font'),
    'textColor':       ('TextColor', 'color'),
    'backColor':       ('BackColor', 'color'),
    'borderColor':     ('BorderColor', 'color'),
    'border':          ('Border', 'border'),
    'font':            ('Font', 'font'),
}

APPEARANCE_SYNONYMS = {
    'цветтекста': 'textColor', 'цветфона': 'backColor', 'цветрамки': 'borderColor',
    'цветтекстазаголовка': 'titleTextColor', 'цветфоназаголовка': 'titleBackColor', 'шрифтзаголовка': 'titleFont',
    'цветтекстаподвала': 'footerTextColor', 'цветфонаподвала': 'footerBackColor', 'шрифтподвала': 'footerFont',
    'шрифт': 'font', 'рамка': 'border',
}

PROP_SYNONYMS = {
    'пометка': 'checked',
    'кнопкавыбора': 'choiceButton', 'кнопкаочистки': 'clearButton', 'кнопкарегулирования': 'spinButton',
    'кнопкавыпадающегосписка': 'dropListButton', 'кнопкасписковоговыбора': 'choiceListButton',
    'кнопкаоткрытия': 'openButton', 'кнопкапоумолчанию': 'defaultButton',
    'быстрыйвыбор': 'quickChoice', 'формавыбора': 'choiceForm', 'историявыборапривводе': 'choiceHistoryOnInput',
    'выборгруппиэлементов': 'choiceFoldersAndItems', 'фиксациявтаблице': 'fixingInTable',
    'путькданнымподвала': 'footerDataPath', 'автоотметканезаполненного': 'markIncomplete',
    'многострочныйрежим': 'multiLine', 'режимпароля': 'passwordMode', 'переноспословам': 'wrap',
    'расположениезаголовка': 'titleLocation', 'пропускатьпривводе': 'skipOnInput',
    'заголовок': 'title', 'ширина': 'width', 'высота': 'height', 'подсказкаввода': 'inputHint',
}

APP_ORDER_FIELD =['titleTextColor', 'titleBackColor', 'titleFont', 'footerTextColor', 'footerBackColor', 'footerFont', 'textColor', 'backColor', 'borderColor', 'border', 'font']

APP_ORDER_DECORATION = ['textColor', 'font', 'backColor', 'borderColor', 'border']

APP_ORDER_BUTTON = ['textColor', 'backColor', 'borderColor', 'font']

PLANNER_NS = 'http://v8.1c.ru/8.3/data/planner'

CHART_NS = 'http://v8.1c.ru/8.2/data/chart'

_PLANNER_REF_RE = re.compile(
    r'^(Enum|Catalog|Document|ChartOfAccounts|ChartOfCalculationTypes|ChartOfCharacteristicTypes|ExchangePlan|BusinessProcess|Task)\.'
    r'|\.EnumValue\.|EmptyRef$'
    r'|^(Перечисление|Справочник|Документ|ПланСчетов|ПланВидовХарактеристик|ПланВидовРасчета|ПланОбмена|БизнесПроцесс|Задача)\.')

CHART_ML_FIELDS = {'title', 'lbFormat', 'lbpFormat', 'vsFormat', 'dtFormat', 'dataSourceDescription', 'labelFormat', 'text'}

CHART_ATTR_FIELDS = {'gaugeQualityBands'}

CHART_FONT_KEYS = ('ref', 'faceName', 'height', 'bold', 'italic', 'underline', 'strikeout', 'kind', 'scale')

GENERIC_SCALARS = [
    ('VerticalAlign', 'verticalAlign', 'value'),
    ('ThroughAlign', 'throughAlign', 'value'),
    ('EnableContentChange', 'enableContentChange', 'bool'),
    ('PictureSize', 'pictureSize', 'value'),
    ('TitleHeight', 'titleHeight', 'value'),
    ('ChildItemsWidth', 'childItemsWidth', 'value'),
    ('ShowLeftMargin', 'showLeftMargin', 'bool'),
    ('CellHyperlink', 'cellHyperlink', 'bool'),
    ('ViewMode', 'viewMode', 'value'),
    ('VerticalScrollBar', 'verticalScrollBar', 'value'),
    ('RowInputMode', 'rowInputMode', 'value'),
    ('Mask', 'mask', 'value'),
    ('CreateButton', 'createButton', 'bool'),
    ('FixingInTable', 'fixingInTable', 'value'),
    ('VerticalSpacing', 'verticalSpacing', 'value'),
    # Spec-fields (document/gauge) - type-specific enum/bool scalars pass-through
    ('HorizontalScrollBar', 'horizontalScrollBar', 'value'),
    ('ViewScalingMode', 'viewScalingMode', 'value'),
    ('Output', 'output', 'value'),
    ('SelectionShowMode', 'selectionShowMode', 'value'),
    ('PointerType', 'pointerType', 'value'),
    ('DrawingSelectionShowMode', 'drawingSelectionShowMode', 'value'),
    ('WarningOnEditRepresentation', 'warningOnEditRepresentation', 'value'),
    ('MarkingAppearance', 'markingAppearance', 'value'),
    ('Protection', 'protection', 'bool'),
    ('Edit', 'edit', 'bool'),
    ('ShowGrid', 'showGrid', 'bool'),
    ('ShowGroups', 'showGroups', 'bool'),
    ('ShowHeaders', 'showHeaders', 'bool'),
    ('ShowRowAndColumnNames', 'showRowAndColumnNames', 'bool'),
    ('ShowCellNames', 'showCellNames', 'bool'),
    ('ShowPercent', 'showPercent', 'bool'),
    # Report-form контекст: интервал группы / представление кнопки в контекстном меню / детальное представление настройки таблицы
    ('HorizontalSpacing', 'horizontalSpacing', 'value'),
    ('RepresentationInContextMenu', 'representationInContextMenu', 'value'),
    ('SettingsNamedItemDetailedRepresentation', 'settingsNamedItemDetailedRepresentation', 'bool'),
    # Хвост: высота элемента списка (radio) / ширина выпадающего списка (input)
    ('ItemHeight', 'itemHeight', 'value'),
    ('DropListWidth', 'dropListWidth', 'value'),
    # Хвост CI-форм: динамический заголовок (Page/Group) / расширенное ред. (input) / высота таблицы по строкам
    ('TitleDataPath', 'titleDataPath', 'value'),
    ('ExtendedEdit', 'extendedEdit', 'bool'),
    ('MaxRowsCount', 'maxRowsCount', 'value'),
    ('AutoMaxRowsCount', 'autoMaxRowsCount', 'bool'),
    ('HeightControlVariant', 'heightControlVariant', 'value'),
    ('EditTextUpdate', 'editTextUpdate', 'value'),
    # Корпусный хвост: свёртка группы / форма попапа / авто-добавление / выделение отрицательных /
    # нач. позиция списка / высота списка выбора / три состояния / прокрутка страницы при сжатии
    ('ControlRepresentation', 'controlRepresentation', 'value'),
    ('ShapeRepresentation', 'shapeRepresentation', 'value'),
    ('AutoAddIncomplete', 'autoAddIncomplete', 'bool'),
    ('MarkNegatives', 'markNegatives', 'bool'),
    ('InitialListView', 'initialListView', 'value'),
    ('ChoiceListHeight', 'choiceListHeight', 'value'),
    ('ThreeState', 'threeState', 'bool'),
    ('ScrollOnCompress', 'scrollOnCompress', 'bool'),
    # Сочетание клавиш — общее свойство (команда — отдельный путь)
    ('Shortcut', 'shortcut', 'value'),
    # Батч простых скаляров (input/radio/group/picDecoration/button; Table-специфичные — отдельно)
    ('IncompleteChoiceMode', 'incompleteChoiceMode', 'value'),
    ('EqualColumnsWidth', 'equalColumnsWidth', 'bool'),
    ('ChildrenAlign', 'childrenAlign', 'value'),
    ('ImageScale', 'imageScale', 'value'),
    ('Zoomable', 'zoomable', 'bool'),
    ('Shape', 'shape', 'value'),
    ('PictureLocation', 'pictureLocation', 'value'),
    # Равная ширина элементов (check/radio) / высота заголовка пункта (radio)
    ('EqualItemsWidth', 'equalItemsWidth', 'bool'),
    ('ItemTitleHeight', 'itemTitleHeight', 'value'),
    # Спец-режим ввода текста (input, моб.: Email/PhoneNumber/...) — листовой enum-скаляр
    ('SpecialTextInputMode', 'specialTextInputMode', 'value'),
    # Ширина пункта (radio/check) / выбор нескольких значений из выпадающего (input)
    ('ItemWidth', 'itemWidth', 'value'),
    ('ShowCheckBoxesInDropList', 'showCheckBoxesInDropList', 'bool'),
    ('MultipleValueDataPath', 'multipleValueDataPath', 'value'),
    ('MultipleValuePresentDataPath', 'multipleValuePresentDataPath', 'value'),
    # Режим авто-показа кнопок открытия/очистки (input, enum)
    ('AutoShowOpenButtonMode', 'autoShowOpenButtonMode', 'value'),
    ('AutoShowClearButtonMode', 'autoShowClearButtonMode', 'value'),
    # Оформление/картинка множественного выбора (input, редко; цвета — текст-контент)
    ('MultipleValuesTextColor', 'multipleValuesTextColor', 'value'),
    ('MultipleValuesBackColor', 'multipleValuesBackColor', 'value'),
    ('MultipleValuePictureShape', 'multipleValuePictureShape', 'value'),
    ('MultipleValuePictureDataPath', 'multipleValuePictureDataPath', 'value'),
    # Хвост листовых скаляров (по 1): автокоррекция / уникальность команды / пустое множ.значение / гориз.сжатие
    ('AutoCorrectionOnTextInput', 'autoCorrectionOnTextInput', 'value'),
    ('SpellCheckingOnTextInput', 'spellCheckingOnTextInput', 'value'),
    ('CommandUniqueness', 'commandUniqueness', 'bool'),
    ('AllowInputEmptyMultipleValues', 'allowInputEmptyMultipleValues', 'bool'),
    ('BehaviorOnHorizontalCompression', 'behaviorOnHorizontalCompression', 'value'),
]

GENERIC_SCALAR_KEYS = {k for _, k, _ in GENERIC_SCALARS}

_TITLE_LOC_MAP = {'none': 'None', 'left': 'Left', 'right': 'Right', 'top': 'Top', 'bottom': 'Bottom', 'auto': 'Auto'}

V8_TYPES = {
    "ValueTable": "v8:ValueTable",
    "ValueTree": "v8:ValueTree",
    "ValueList": "v8:ValueListType",
    "TypeDescription": "v8:TypeDescription",
    "Universal": "v8:Universal",
    "FixedArray": "v8:FixedArray",
    "FixedStructure": "v8:FixedStructure",
}

UI_TYPES = {
    "FormattedString": "v8ui:FormattedString",
    "Picture": "v8ui:Picture",
    "Color": "v8ui:Color",
    "Font": "v8ui:Font",
}

DCS_MAP = {
    "DataCompositionSettings": "dcsset:DataCompositionSettings",
    "DataCompositionSchema": "dcssch:DataCompositionSchema",
    "DataCompositionComparisonType": "dcscor:DataCompositionComparisonType",
}

CFG_REF_PATTERN = re.compile(
    r'^(CatalogRef|CatalogObject|DocumentRef|DocumentObject|EnumRef|'
    r'ChartOfAccountsRef|ChartOfAccountsObject|ChartOfCharacteristicTypesRef|ChartOfCharacteristicTypesObject|'
    r'ChartOfCalculationTypesRef|ChartOfCalculationTypesObject|'
    r'ExchangePlanRef|ExchangePlanObject|BusinessProcessRef|BusinessProcessObject|TaskRef|TaskObject|'
    r'InformationRegisterRecordSet|InformationRegisterRecordManager|'
    r'AccumulationRegisterRecordSet|AccountingRegisterRecordSet|'
    r'ConstantsSet|DataProcessorObject|ReportObject)\.'
)

KNOWN_INVALID_TYPES = {
    'FormDataStructure': 'Runtime type. Use object type without cfg: prefix (e.g. CatalogObject.Контрагенты, DocumentObject.Приход)',
    'FormDataCollection': 'Runtime type. Use ValueTable',
    'FormDataTree': 'Runtime type. Use ValueTree',
    'FormDataTreeItem': 'Runtime type, not valid in XML',
    'FormDataCollectionItem': 'Runtime type, not valid in XML',
    'FormGroup': 'UI element type, not a data type',
    'FormField': 'UI element type, not a data type',
    'FormButton': 'UI element type, not a data type',
    'FormDecoration': 'UI element type, not a data type',
    'FormTable': 'UI element type, not a data type',
}

_FORM_TYPE_SYNONYMS = {
    "строка": "string", "число": "decimal", "булево": "boolean",
    "дата": "date", "датавремя": "dateTime",
    "number": "decimal", "bool": "boolean",
    "справочникссылка": "CatalogRef", "справочникобъект": "CatalogObject",
    "документссылка": "DocumentRef", "документобъект": "DocumentObject",
    "перечислениессылка": "EnumRef",
    "плансчетовссылка": "ChartOfAccountsRef",
    "планвидовхарактеристикссылка": "ChartOfCharacteristicTypesRef",
    "планвидоврасчётассылка": "ChartOfCalculationTypesRef",
    "планвидоврасчетассылка": "ChartOfCalculationTypesRef",
    "планобменассылка": "ExchangePlanRef",
    "бизнеспроцессссылка": "BusinessProcessRef",
    "задачассылка": "TaskRef",
    "определяемыйтип": "DefinedType",
    "характеристика": "Characteristic",
    "любаяссылка": "AnyRef",
    "любаяссылкаиб": "AnyIBRef",
    # Платформенные v8-типы (forgiving: англ. без префикса + рус.) → каноничный с префиксом v8:
    "standardperiod": "v8:StandardPeriod",
    "стандартныйпериод": "v8:StandardPeriod",
    "standardbeginningdate": "v8:StandardBeginningDate",
    "стандартнаядатаначала": "v8:StandardBeginningDate",
    "uuid": "v8:UUID",
    "уникальныйидентификатор": "v8:UUID",
    "списокзначений": "ValueList",
}

TYPE_SYNONYMS = _FORM_TYPE_SYNONYMS

valid_enum_values = {
    "ActionPurpose": ["Usual", "Create", "Finish"],
    "AppearanceInCard": ["Auto", "Extended"],
    "AppearanceMode": ["Auto", "CommandBar", "UsualGroup"],
    "AutoAddIncomplete": ["true", "false", "auto"],
    "AutoCapitalizationOnTextInput": ["Auto", "None", "Words", "Sentences", "AllCharacters"],
    "AutoChoiceIncomplete": ["true", "false", "auto"],
    "AutoCorrectionOnTextInput": ["Auto", "Use", "DontUse"],
    "AutoMarkIncomplete": ["true", "false", "auto"],
    "AutoSaveDataInSettings": ["DontUse", "Use"],
    "AutoShowClearButtonMode": ["Auto", "Always", "FilledOnly"],
    "AutoShowOpenButtonMode": ["Auto", "Always", "FilledOnly"],
    "AutoShowState": ["Auto", "DontShow", "Show", "ShowOnComposition"],
    "AutoTime": ["DontUse", "Last", "First", "CurrentOrLast", "CurrentOrFirst"],
    "AutoWidthInTable": ["Auto", "ByData", "None", "ByDataAndTitle"],
    "AutofillHint": ["DontUse", "FullName", "GivenName", "FamilyName", "MiddleName", "NamePrefix", "NameSuffix", "Street", "City", "Region", "Country", "PostalCode", "UserName", "Password", "NewPassword", "OneTimeCode", "Email", "PhoneNumber", "CreditCardNumber"],
    "BackPictureEffect": ["Auto", "None", "Semitransparency", "SemitransparencyAndBlur"],
    "BackgroundShowMode": ["Auto", "DontShow", "ShowAndIncreaseSize", "ShowAndDontIncreaseSize"],
    "Behavior": ["Usual", "Collapsible", "PopUp", "Auto"],
    "BehaviorOnHorizontalCompression": ["Auto", "HideItemsByImportance", "MoveItemsByImportance"],
    "ButtonImportance": ["Main", "Normal", "Supplementary"],
    "CardBehaviorOnVerticalCompression": ["Auto", "MoveItemsToSwipeablePages", "HideItems"],
    "CardPictureAndTitleAlign": ["Auto", "LeftHorizontallySidesVertically", "CenterHorizontallySidesVertically", "CenterHorizontallyCenterVertically"],
    "CardRepresentationType": ["Usual", "Group"],
    "CellActionsButtonViewMode": ["Auto", "DontShow", "ShowOnHover"],
    "CellHyperlinkDisplayVariant": ["Auto", "Always", "OnRowHover"],
    "CellHyperlinkRepresentation": ["Auto", "Show", "DontShow"],
    "CellHyperlinksRepresentation": ["Auto", "AutoForSingle", "ForAll", "DontShow"],
    "CellMark": ["None", "ShapeUnderTextOval", "IconCircle"],
    "CheckBoxType": ["Auto", "CheckBox", "Tumbler", "Switcher"],
    "ChildItemsTitleLocation": ["Auto", "Left", "LeftIfPossible", "Top"],
    "ChildItemsWidth": ["Auto", "Equal", "LeftWide", "LeftWidest", "LeftNarrow", "LeftNarrowest"],
    "ChildrenAlign": ["Auto", "None", "ItemsLeftTitlesLeft", "ItemsRightTitlesLeft", "ItemsLeftTitlesRight", "ItemsRightTitlesRight", "TitlesLeftDataLeft", "TitlesLeftDataRight", "TitlesRightDataLeft", "TitlesRightDataRight", "TitlesLeftDataAuto"],
    "ChoiceButton": ["true", "false", "auto"],
    "ChoiceButtonRepresentation": ["Auto", "ShowInDropList", "ShowInDropListAndInInputField", "ShowInInputField"],
    "InputField.ChoiceFoldersAndItems": ["Items", "Folders", "FoldersAndItems", "Auto"],
    "Table.ChoiceFoldersAndItems": ["Items", "Folders", "FoldersAndItems"],
    "ChoiceHistoryOnInput": ["Auto", "DontUse"],
    "ChoiceListButton": ["true", "false", "auto"],
    "ClearButton": ["true", "false", "auto"],
    "CollapseItemsByImportanceVariant": ["Auto", "Use", "DontUse"],
    "CommandBarLocation": ["None", "Auto", "Top", "Bottom"],
    "ComplexSettingsViewMode": ["Show", "DontShow"],
    "ControlRepresentation": ["TitleHyperlink", "Picture", "Button", "ButtonInParentElement"],
    "ConversationsRepresentation": ["Auto", "Show", "DontShow"],
    "CreateButton": ["true", "false", "auto"],
    "Command.CurrentRowUse": ["Use", "DontUse", "Auto"],
    "Pages.CurrentRowUse": ["Use", "DontUse", "Auto"],
    "Table.CurrentRowUse": ["Auto", "Choice", "SelectionPresentation", "SelectionPresentationAndChoice"],
    "UsualGroup.CurrentRowUse": ["Use", "DontUse", "Auto"],
    "DisplayImportance": ["Auto", "VeryHigh", "High", "Usual", "Low", "VeryLow"],
    "DrawingSelectionShowMode": ["Show", "DontShow", "Auto"],
    "DropListButton": ["true", "false", "auto"],
    "EditMode": ["Directly", "Enter", "EnterOnInput", "Auto"],
    "EditTextUpdate": ["Auto", "DontUse", "OnValueChange", "Always"],
    "EnterKeyBehavior": ["ControlNavigation", "DefaultButton"],
    "EqualColumnsWidth": ["true", "false", "auto"],
    "EqualItemsWidth": ["true", "false", "auto"],
    "ExtendedEdit": ["true", "false", "auto"],
    "FileDragMode": ["AsFile", "AsFileRef"],
    "FillCheck": ["DontCheck", "ShowError"],
    "FixInCard": ["true", "false", "auto"],
    "FixingInTable": ["None", "Left", "Right"],
    "FooterHorizontalAlign": ["Left", "Center", "Right", "Auto"],
    "ColumnGroup.Group": ["Horizontal", "Vertical", "InCell"],
    "Form.Group": ["Horizontal", "Vertical", "HorizontalIfPossible", "AlwaysHorizontal", "Auto", "AutoScreenTypeSensitive"],
    "Page.Group": ["Horizontal", "Vertical", "HorizontalIfPossible", "AlwaysHorizontal", "Auto", "AutoScreenTypeSensitive"],
    "UsualGroup.Group": ["Horizontal", "Vertical", "HorizontalIfPossible", "AlwaysHorizontal", "Auto", "AutoScreenTypeSensitive"],
    "GroupHorizontalAlign": ["Left", "Center", "Right", "Auto"],
    "GroupVerticalAlign": ["Top", "Center", "Bottom", "Auto"],
    "HeaderHorizontalAlign": ["Left", "Center", "Right", "Auto"],
    "InputField.HeightControlVariant": ["Auto", "UseHeightInFormRows", "UseContentHeight"],
    "Table.HeightControlVariant": ["Auto", "UseHeightInFormRows", "UseHeightInTableRows", "UseContentHeight"],
    "HierarchyPanelLocation": ["Auto", "None"],
    "HorizontalAlign": ["Left", "Center", "Right", "Auto"],
    "HorizontalLinesBWA": ["true", "false", "auto"],
    "HorizontalLocation": ["Left", "Center", "Right", "Auto"],
    "Table.HorizontalScrollBar": ["DontUse", "UseAlways", "AutoUse"],
    "HorizontalSpacing": ["Auto", "None", "Half", "Single", "OneAndHalf", "Double"],
    "AutoCommandBar.HorizontalStretch": ["true", "false", "auto"],
    "ButtonGroup.HorizontalStretch": ["true", "false", "auto"],
    "CheckBoxField.HorizontalStretch": ["true", "false", "auto"],
    "ColumnGroup.HorizontalStretch": ["true", "false", "auto"],
    "CommandBar.HorizontalStretch": ["true", "false", "auto"],
    "ContextMenu.HorizontalStretch": ["true", "false", "auto"],
    "ExtendedTooltip.HorizontalStretch": ["true", "false", "auto"],
    "InputField.HorizontalStretch": ["true", "false", "auto"],
    "LabelDecoration.HorizontalStretch": ["true", "false", "auto"],
    "LabelField.HorizontalStretch": ["true", "false", "auto"],
    "Page.HorizontalStretch": ["true", "false", "auto"],
    "Pages.HorizontalStretch": ["true", "false", "auto"],
    "PictureDecoration.HorizontalStretch": ["true", "false", "auto"],
    "Popup.HorizontalStretch": ["true", "false", "auto"],
    "RadioButtonField.HorizontalStretch": ["true", "false", "auto"],
    "SearchControlAddition.HorizontalStretch": ["true", "false", "auto"],
    "SearchStringAddition.HorizontalStretch": ["true", "false", "auto"],
    "UsualGroup.HorizontalStretch": ["true", "false", "auto"],
    "ViewStatusAddition.HorizontalStretch": ["true", "false", "auto"],
    "Importance": ["Main", "Normal", "Supplementary"],
    "IncompleteChoiceMode": ["OnEnterPressed", "OnActivate"],
    "InitialListView": ["Beginning", "End", "Auto"],
    "InitialRowActivation": ["Auto", "Activate", "NoActivate"],
    "InitialTreeView": ["NoExpand", "ExpandTopLevel", "ExpandAllLevels"],
    "IntervalsSelectionMode": ["Auto", "Multiple", "Single", "None"],
    "KeyType": ["Auto", "FieldValue", "RowKey", "RowNumber"],
    "LocationInCommandBar": ["Auto", "InAdditionalSubmenu", "InCommandBar", "InCommandBarAndInAdditionalSubmenu"],
    "MarkNegatives": ["true", "false", "auto"],
    "MarkRequiredComplete": ["true", "false", "auto"],
    "MarkingAppearance": ["DontShow", "TopLeft", "BottomRight", "BothSides"],
    "MobileDeviceTableType": ["Auto", "List", "Cards"],
    "MultiLine": ["true", "false", "auto"],
    "MultipleValuePictureShape": ["Auto", "Rect", "Circle", "Square"],
    "MultipleValuePictureSize": ["Auto", "Small", "Medium", "Large"],
    "MultipleValuesHyperlink": ["true", "false", "auto"],
    "OnMainServerUnavalableBehavior": ["Auto", "MakeDisable", "DontChangeBehavior"],
    "OnScreenKeyboardReturnKeyText": ["Auto", "Return", "Go", "Join", "Next", "Search", "Send", "Done", "Continue"],
    "OnlyInAllActions": ["true", "false", "auto"],
    "OpenButton": ["true", "false", "auto"],
    "Orientation": ["Horizontal", "Vertical", "HorizontalIfPossible"],
    "Output": ["Auto", "Enable", "Disable"],
    "PagesRepresentation": ["None", "TabsOnTop", "TabsOnBottom", "TabsOnLeftHorizontal", "TabsOnRightHorizontal", "Swipe", "Auto"],
    "PasswordMode": ["true", "false", "auto"],
    "PictureLocation": ["Auto", "Left", "Right", "Top", "Bottom"],
    "PictureSize": ["RealSize", "Stretch", "Proportionally", "Tile", "AutoSize", "RealSizeIgnoreScale", "AutoSizeIgnoreScale", "ByFontSize"],
    "PlacementArea": ["mainCmdsLeft", "autoCmds", "userCmds", "mainCmdsRight"],
    "PointerType": ["Special", "Regular"],
    "QuickChoice": ["true", "false", "auto"],
    "RadioButtonType": ["Auto", "RadioButtons", "Tumbler"],
    "RefreshRequest": ["None", "PullFromTop", "PullFromBottom", "PullFromTopOrBottom"],
    "ReportFormType": ["Main", "Settings", "Variant"],
    "ReportResultViewMode": ["Auto", "Default", "Compact"],
    "Button.Representation": ["Text", "Picture", "PictureAndText", "Auto"],
    "ButtonGroup.Representation": ["Auto", "Usual", "Compact"],
    "Command.Representation": ["Text", "Picture", "TextPicture", "Auto"],
    "Popup.Representation": ["Text", "Picture", "PictureAndText", "Auto"],
    "ProgressBarField.Representation": ["Smooth", "Broken", "BrokenTilt"],
    "Table.Representation": ["List", "HierarchicalList", "Tree"],
    "UsualGroup.Representation": ["Auto", "None", "StrongSeparation", "WeakSeparation", "NormalSeparation", "GroupBox", "Line", "Margin"],
    "RepresentationInContextMenu": ["None", "AdditionalInContextMenu", "OnlyInContextMenu", "Auto"],
    "RowActionsShowType": ["Auto", "DontShow", "ShowOnHover", "ShowAlways"],
    "RowInputMode": ["EndOfList", "EndOfWindow", "AfterCurrentRow", "BeforeCurrentRow"],
    "RowSelectionMode": ["Auto", "Cell", "Row"],
    "SaveColors": ["Auto", "ForUser", "ByKeyForUser", "DontUse"],
    "SaveDataInSettings": ["DontUse", "UseList"],
    "ScaleVariant": ["Auto", "Normal", "Compact", "NormalIfPossible"],
    "ScalingMode": ["Auto", "Normal", "Compact"],
    "Page.ScrollOnCompress": ["true", "false", "auto"],
    "UsualGroup.ScrollOnCompress": ["true", "false", "auto"],
    "SearchControlLocation": ["Auto", "None", "CommandBar"],
    "SearchOnInput": ["Use", "DontUse", "Auto"],
    "SearchStringLocation": ["Auto", "None", "CommandBar", "Top", "Bottom", "FormCaption", "PullFromTop"],
    "SelectedRowsUse": ["Use", "DontUse", "Auto"],
    "CalendarField.SelectionMode": ["Single", "Multiple", "Interval"],
    "Table.SelectionMode": ["SingleRow", "MultiRow"],
    "SelectionShowMode": ["WhenActive", "Always", "DontShow", "WhenMultipleCellsSelected", "WhenMultipleCellsSelectedWhenActive"],
    "Shape": ["Auto", "Usual", "Oval"],
    "ShapeRepresentation": ["Auto", "Always", "WhenActive", "None"],
    "ShowCheckBoxesInDropList": ["true", "false", "auto"],
    "ShowCommandBar": ["true", "false", "auto"],
    "ShowHorizontalLinesFlag": ["true", "false", "auto"],
    "ColumnGroup.ShowTitle": ["true", "false", "auto"],
    "Form.ShowTitle": ["true", "false", "auto"],
    "Page.ShowTitle": ["true", "false", "auto"],
    "UsualGroup.ShowTitle": ["true", "false", "auto"],
    "ShowTitleInCard": ["true", "false", "auto"],
    "ShowVerticalLinesFlag": ["true", "false", "auto"],
    "SkipOnInput": ["true", "false", "auto"],
    "SpecialTextInputMode": ["Auto", "None", "DigitsAndPunctuation", "URL", "Email", "PhoneNumber", "Digits"],
    "SpellCheckingOnTextInput": ["Auto", "Use", "DontUse"],
    "SpinButton": ["true", "false", "auto"],
    "SpreadsheetDocumentMultipleSelectionPanelViewMode": ["Auto", "DontShow", "ShowOnMultipleSelection", "ShowAlways"],
    "TableLocation": ["Auto", "Left", "Right", "None"],
    "TextSize": ["Enlarged", "Normal", "Reduced"],
    "ThroughAlign": ["Use", "DontUse", "Auto"],
    "TimeChoiceMode": ["Auto", "DontChoose", "CustomTime", "Interval1Minute", "Interval5Minutes", "Interval10Minutes", "Interval15Minutes", "Interval15And20Minutes", "Interval20Minutes", "Interval30Minutes", "Interval60Minutes"],
    "TitleLocation": ["None", "Auto", "Left", "Top", "Right", "Bottom"],
    "ToolTipRepresentation": ["Auto", "None", "Balloon", "Button", "ShowAuto", "ShowTop", "ShowLeft", "ShowBottom", "ShowRight"],
    "TumblerRepresentation": ["Text", "Picture", "Auto"],
    "Button.Type": ["CommandBarButton", "UsualButton", "Hyperlink", "CommandBarHyperlink"],
    "UpdateOnDataChange": ["Auto", "DontUpdate"],
    "UseAlternationRowColorBWA": ["true", "false", "auto"],
    "UseCopy": ["true", "false", "auto"],
    "UseForFoldersAndItems": ["Items", "Folders", "FoldersAndItems"],
    "UsePostingMode": ["Regular", "RealTime", "Ask", "Auto"],
    "ValuesSelectionMode": ["Auto", "Multiple", "Single", "None"],
    "VerticalAlign": ["Top", "Center", "Bottom", "Auto"],
    "VerticalLinesBWA": ["true", "false", "auto"],
    "VerticalScroll": ["auto", "use", "useIfNecessary", "useWithoutStretch"],
    "Table.VerticalScrollBar": ["DontUse", "UseAlways", "AutoUse"],
    "VerticalSpacing": ["Auto", "None", "Half", "Single", "OneAndHalf", "Double"],
    "AutoCommandBar.VerticalStretch": ["true", "false", "auto"],
    "ButtonGroup.VerticalStretch": ["true", "false", "auto"],
    "ColumnGroup.VerticalStretch": ["true", "false", "auto"],
    "CommandBar.VerticalStretch": ["true", "false", "auto"],
    "ContextMenu.VerticalStretch": ["true", "false", "auto"],
    "ExtendedTooltip.VerticalStretch": ["true", "false", "auto"],
    "InputField.VerticalStretch": ["true", "false", "auto"],
    "LabelDecoration.VerticalStretch": ["true", "false", "auto"],
    "LabelField.VerticalStretch": ["true", "false", "auto"],
    "Page.VerticalStretch": ["true", "false", "auto"],
    "Pages.VerticalStretch": ["true", "false", "auto"],
    "PictureDecoration.VerticalStretch": ["true", "false", "auto"],
    "Popup.VerticalStretch": ["true", "false", "auto"],
    "UsualGroup.VerticalStretch": ["true", "false", "auto"],
    "ViewMode": ["All", "QuickAccess"],
    "ViewModeApplicationOnSetReportResult": ["Auto", "Apply", "DontApply"],
    "ViewScalingMode": ["Auto", "Normal", "Large"],
    "ViewStatusLocation": ["Auto", "None", "Top", "Bottom"],
    "WarningOnEditRepresentation": ["Show", "DontShow", "Auto"],
    "WidthInCard": ["Auto", "Full", "Half"],
    "WindowOpeningMode": ["Auto", "DontBlock", "LockOwner", "LockWholeInterface", "Independent", "LockOwnerWindow"],
}

enum_value_aliases = {
    "TitlesLeftDataLeft": "ItemsLeftTitlesLeft",
    "TitlesLeftDataRight": "ItemsRightTitlesLeft",
    "TitlesRightDataLeft": "ItemsLeftTitlesRight",
    "TitlesRightDataRight": "ItemsRightTitlesRight",
    "GroupBox": "StrongSeparation",
    "Margin": "NormalSeparation",
    "Square": "Rect",
}

enum_default_values = {
    "Attribute.FillCheck": "DontCheck",
    "AutoCommandBar.GroupHorizontalAlign": "Auto",
    "AutoCommandBar.GroupVerticalAlign": "Auto",
    "AutoCommandBar.HorizontalAlign": "Left",
    "AutoCommandBar.HorizontalStretch": "auto",
    "AutoCommandBar.ToolTipRepresentation": "Auto",
    "AutoCommandBar.VerticalStretch": "auto",
    "Button.GroupHorizontalAlign": "Auto",
    "Button.GroupVerticalAlign": "Auto",
    "Button.LocationInCommandBar": "Auto",
    "Button.OnMainServerUnavalableBehavior": "Auto",
    "Button.PictureLocation": "Auto",
    "Button.PlacementArea": "userCmds",
    "Button.Representation": "Auto",
    "Button.RepresentationInContextMenu": "Auto",
    "Button.Shape": "Auto",
    "Button.ShapeRepresentation": "Auto",
    "Button.SkipOnInput": "auto",
    "Button.ToolTipRepresentation": "Auto",
    "ButtonGroup.GroupHorizontalAlign": "Auto",
    "ButtonGroup.GroupVerticalAlign": "Auto",
    "ButtonGroup.HorizontalStretch": "auto",
    "ButtonGroup.PlacementArea": "userCmds",
    "ButtonGroup.Representation": "Auto",
    "ButtonGroup.ToolTipRepresentation": "Auto",
    "ButtonGroup.VerticalStretch": "auto",
    "CalendarField.EditMode": "Enter",
    "CalendarField.FixingInTable": "None",
    "CalendarField.FooterHorizontalAlign": "Auto",
    "CalendarField.GroupHorizontalAlign": "Auto",
    "CalendarField.GroupVerticalAlign": "Auto",
    "CalendarField.HeaderHorizontalAlign": "Left",
    "CalendarField.HorizontalAlign": "Auto",
    "CalendarField.OnMainServerUnavalableBehavior": "Auto",
    "CalendarField.SelectionMode": "Single",
    "CalendarField.SkipOnInput": "auto",
    "CalendarField.TitleLocation": "Auto",
    "CalendarField.ToolTipRepresentation": "Auto",
    "CalendarField.VerticalAlign": "Auto",
    "CalendarField.WarningOnEditRepresentation": "Auto",
    "ChartField.EditMode": "Enter",
    "ChartField.FixingInTable": "None",
    "ChartField.FooterHorizontalAlign": "Auto",
    "ChartField.GroupHorizontalAlign": "Auto",
    "ChartField.GroupVerticalAlign": "Auto",
    "ChartField.HeaderHorizontalAlign": "Left",
    "ChartField.HorizontalAlign": "Auto",
    "ChartField.OnMainServerUnavalableBehavior": "Auto",
    "ChartField.SkipOnInput": "auto",
    "ChartField.TitleLocation": "Auto",
    "ChartField.ToolTipRepresentation": "Auto",
    "ChartField.VerticalAlign": "Auto",
    "ChartField.WarningOnEditRepresentation": "Auto",
    "CheckBoxField.EditMode": "Enter",
    "CheckBoxField.EqualItemsWidth": "auto",
    "CheckBoxField.FixingInTable": "None",
    "CheckBoxField.FooterHorizontalAlign": "Auto",
    "CheckBoxField.GroupHorizontalAlign": "Auto",
    "CheckBoxField.GroupVerticalAlign": "Auto",
    "CheckBoxField.HeaderHorizontalAlign": "Left",
    "CheckBoxField.HorizontalAlign": "Auto",
    "CheckBoxField.OnMainServerUnavalableBehavior": "Auto",
    "CheckBoxField.SkipOnInput": "auto",
    "CheckBoxField.TitleLocation": "Auto",
    "CheckBoxField.ToolTipRepresentation": "Auto",
    "CheckBoxField.VerticalAlign": "Auto",
    "CheckBoxField.WarningOnEditRepresentation": "Auto",
    "Column.FillCheck": "DontCheck",
    "ColumnGroup.FixingInTable": "None",
    "ColumnGroup.Group": "Vertical",
    "ColumnGroup.GroupHorizontalAlign": "Auto",
    "ColumnGroup.GroupVerticalAlign": "Auto",
    "ColumnGroup.HeaderHorizontalAlign": "Auto",
    "ColumnGroup.HorizontalStretch": "auto",
    "ColumnGroup.ToolTipRepresentation": "Auto",
    "ColumnGroup.VerticalStretch": "auto",
    "Command.CurrentRowUse": "Auto",
    "Command.Representation": "Auto",
    "CommandBar.GroupHorizontalAlign": "Auto",
    "CommandBar.GroupVerticalAlign": "Auto",
    "CommandBar.HorizontalLocation": "Left",
    "CommandBar.HorizontalStretch": "auto",
    "CommandBar.ToolTipRepresentation": "Auto",
    "CommandBar.VerticalStretch": "auto",
    "ContextMenu.GroupHorizontalAlign": "Auto",
    "ContextMenu.GroupVerticalAlign": "Auto",
    "ContextMenu.HorizontalStretch": "auto",
    "ContextMenu.ToolTipRepresentation": "Auto",
    "ContextMenu.VerticalStretch": "auto",
    "ExtendedTooltip.GroupHorizontalAlign": "Auto",
    "ExtendedTooltip.GroupVerticalAlign": "Auto",
    "ExtendedTooltip.HorizontalAlign": "Left",
    "ExtendedTooltip.HorizontalStretch": "auto",
    "ExtendedTooltip.OnMainServerUnavalableBehavior": "Auto",
    "ExtendedTooltip.SkipOnInput": "auto",
    "ExtendedTooltip.ToolTipRepresentation": "Auto",
    "ExtendedTooltip.VerticalAlign": "Auto",
    "ExtendedTooltip.VerticalStretch": "auto",
    "Form.AutoSaveDataInSettings": "DontUse",
    "Form.ChildItemsWidth": "Auto",
    "Form.ChildrenAlign": "Auto",
    "Form.CollapseItemsByImportanceVariant": "Auto",
    "Form.CommandBarLocation": "Auto",
    "Form.ConversationsRepresentation": "Auto",
    "Form.EnterKeyBehavior": "ControlNavigation",
    "Form.Group": "Vertical",
    "Form.HorizontalAlign": "Auto",
    "Form.HorizontalSpacing": "Auto",
    "Form.SaveDataInSettings": "DontUse",
    "Form.ScalingMode": "Auto",
    "Form.VerticalAlign": "Auto",
    "Form.VerticalScroll": "auto",
    "Form.VerticalSpacing": "Auto",
    "Form.WindowOpeningMode": "Independent",
    "FormattedDocumentField.EditMode": "Enter",
    "FormattedDocumentField.FixingInTable": "None",
    "FormattedDocumentField.FooterHorizontalAlign": "Auto",
    "FormattedDocumentField.GroupHorizontalAlign": "Auto",
    "FormattedDocumentField.GroupVerticalAlign": "Auto",
    "FormattedDocumentField.HeaderHorizontalAlign": "Left",
    "FormattedDocumentField.HorizontalAlign": "Auto",
    "FormattedDocumentField.OnMainServerUnavalableBehavior": "Auto",
    "FormattedDocumentField.Output": "Auto",
    "FormattedDocumentField.SkipOnInput": "auto",
    "FormattedDocumentField.TitleLocation": "Auto",
    "FormattedDocumentField.ToolTipRepresentation": "Auto",
    "FormattedDocumentField.VerticalAlign": "Auto",
    "FormattedDocumentField.WarningOnEditRepresentation": "Auto",
    "GraphicalSchemaField.EditMode": "Enter",
    "GraphicalSchemaField.FixingInTable": "None",
    "GraphicalSchemaField.FooterHorizontalAlign": "Auto",
    "GraphicalSchemaField.GroupHorizontalAlign": "Auto",
    "GraphicalSchemaField.GroupVerticalAlign": "Auto",
    "GraphicalSchemaField.HeaderHorizontalAlign": "Left",
    "GraphicalSchemaField.HorizontalAlign": "Auto",
    "GraphicalSchemaField.OnMainServerUnavalableBehavior": "Auto",
    "GraphicalSchemaField.Output": "Auto",
    "GraphicalSchemaField.SkipOnInput": "auto",
    "GraphicalSchemaField.TitleLocation": "Auto",
    "GraphicalSchemaField.ToolTipRepresentation": "Auto",
    "GraphicalSchemaField.VerticalAlign": "Auto",
    "GraphicalSchemaField.WarningOnEditRepresentation": "Auto",
    "HTMLDocumentField.EditMode": "Enter",
    "HTMLDocumentField.FixingInTable": "None",
    "HTMLDocumentField.FooterHorizontalAlign": "Auto",
    "HTMLDocumentField.GroupHorizontalAlign": "Auto",
    "HTMLDocumentField.GroupVerticalAlign": "Auto",
    "HTMLDocumentField.HeaderHorizontalAlign": "Left",
    "HTMLDocumentField.HorizontalAlign": "Auto",
    "HTMLDocumentField.OnMainServerUnavalableBehavior": "Auto",
    "HTMLDocumentField.Output": "Auto",
    "HTMLDocumentField.SkipOnInput": "auto",
    "HTMLDocumentField.TitleLocation": "Auto",
    "HTMLDocumentField.ToolTipRepresentation": "Auto",
    "HTMLDocumentField.VerticalAlign": "Auto",
    "HTMLDocumentField.WarningOnEditRepresentation": "Auto",
    "InputField.AutoCapitalizationOnTextInput": "Auto",
    "InputField.AutoChoiceIncomplete": "auto",
    "InputField.AutoCorrectionOnTextInput": "Auto",
    "InputField.AutoMarkIncomplete": "auto",
    "InputField.AutoShowClearButtonMode": "Auto",
    "InputField.AutoShowOpenButtonMode": "Auto",
    "InputField.AutofillHint": "DontUse",
    "InputField.ChoiceButton": "auto",
    "InputField.ChoiceButtonRepresentation": "Auto",
    "InputField.ChoiceFoldersAndItems": "Auto",
    "InputField.ChoiceHistoryOnInput": "Auto",
    "InputField.ChoiceListButton": "auto",
    "InputField.ClearButton": "auto",
    "InputField.CreateButton": "auto",
    "InputField.DropListButton": "auto",
    "InputField.EditMode": "Enter",
    "InputField.EditTextUpdate": "Auto",
    "InputField.ExtendedEdit": "auto",
    "InputField.FixingInTable": "None",
    "InputField.FooterHorizontalAlign": "Auto",
    "InputField.GroupHorizontalAlign": "Auto",
    "InputField.GroupVerticalAlign": "Auto",
    "InputField.HeaderHorizontalAlign": "Left",
    "InputField.HeightControlVariant": "Auto",
    "InputField.HorizontalAlign": "Auto",
    "InputField.HorizontalStretch": "auto",
    "InputField.IncompleteChoiceMode": "OnEnterPressed",
    "InputField.MarkNegatives": "auto",
    "InputField.MultiLine": "auto",
    "InputField.MultipleValuePictureShape": "Auto",
    "InputField.MultipleValuePictureSize": "Auto",
    "InputField.MultipleValuesHyperlink": "auto",
    "InputField.OnMainServerUnavalableBehavior": "Auto",
    "InputField.OnScreenKeyboardReturnKeyText": "Auto",
    "InputField.OpenButton": "auto",
    "InputField.PasswordMode": "auto",
    "InputField.QuickChoice": "auto",
    "InputField.ShowCheckBoxesInDropList": "auto",
    "InputField.SkipOnInput": "auto",
    "InputField.SpecialTextInputMode": "Auto",
    "InputField.SpellCheckingOnTextInput": "Auto",
    "InputField.SpinButton": "auto",
    "InputField.TitleLocation": "Auto",
    "InputField.ToolTipRepresentation": "Auto",
    "InputField.VerticalAlign": "Auto",
    "InputField.VerticalStretch": "auto",
    "InputField.WarningOnEditRepresentation": "Auto",
    "LabelDecoration.GroupHorizontalAlign": "Auto",
    "LabelDecoration.GroupVerticalAlign": "Auto",
    "LabelDecoration.HorizontalAlign": "Left",
    "LabelDecoration.HorizontalStretch": "auto",
    "LabelDecoration.OnMainServerUnavalableBehavior": "Auto",
    "LabelDecoration.SkipOnInput": "auto",
    "LabelDecoration.ToolTipRepresentation": "Auto",
    "LabelDecoration.VerticalAlign": "Auto",
    "LabelDecoration.VerticalStretch": "auto",
    "LabelField.EditMode": "Enter",
    "LabelField.FixingInTable": "None",
    "LabelField.FooterHorizontalAlign": "Auto",
    "LabelField.GroupHorizontalAlign": "Auto",
    "LabelField.GroupVerticalAlign": "Auto",
    "LabelField.HeaderHorizontalAlign": "Left",
    "LabelField.HorizontalAlign": "Auto",
    "LabelField.HorizontalStretch": "auto",
    "LabelField.MarkNegatives": "auto",
    "LabelField.OnMainServerUnavalableBehavior": "Auto",
    "LabelField.PasswordMode": "auto",
    "LabelField.SkipOnInput": "auto",
    "LabelField.TitleLocation": "Auto",
    "LabelField.ToolTipRepresentation": "Auto",
    "LabelField.VerticalAlign": "Auto",
    "LabelField.VerticalStretch": "auto",
    "LabelField.WarningOnEditRepresentation": "Auto",
    "Page.ChildItemsWidth": "Auto",
    "Page.ChildrenAlign": "Auto",
    "Page.Group": "Vertical",
    "Page.GroupHorizontalAlign": "Auto",
    "Page.GroupVerticalAlign": "Auto",
    "Page.HorizontalAlign": "Auto",
    "Page.HorizontalSpacing": "Auto",
    "Page.HorizontalStretch": "auto",
    "Page.ToolTipRepresentation": "Auto",
    "Page.VerticalAlign": "Auto",
    "Page.VerticalSpacing": "Auto",
    "Page.VerticalStretch": "auto",
    "Pages.CurrentRowUse": "Auto",
    "Pages.GroupHorizontalAlign": "Auto",
    "Pages.GroupVerticalAlign": "Auto",
    "Pages.HorizontalStretch": "auto",
    "Pages.PagesRepresentation": "Auto",
    "Pages.ToolTipRepresentation": "Auto",
    "Pages.VerticalStretch": "auto",
    "PeriodField.EditMode": "Enter",
    "PeriodField.FixingInTable": "None",
    "PeriodField.FooterHorizontalAlign": "Auto",
    "PeriodField.GroupHorizontalAlign": "Auto",
    "PeriodField.GroupVerticalAlign": "Auto",
    "PeriodField.HeaderHorizontalAlign": "Left",
    "PeriodField.HorizontalAlign": "Auto",
    "PeriodField.OnMainServerUnavalableBehavior": "Auto",
    "PeriodField.SkipOnInput": "auto",
    "PeriodField.TitleLocation": "Auto",
    "PeriodField.ToolTipRepresentation": "Auto",
    "PeriodField.VerticalAlign": "Auto",
    "PeriodField.WarningOnEditRepresentation": "Auto",
    "PictureDecoration.FileDragMode": "AsFileRef",
    "PictureDecoration.GroupHorizontalAlign": "Auto",
    "PictureDecoration.GroupVerticalAlign": "Auto",
    "PictureDecoration.HorizontalStretch": "auto",
    "PictureDecoration.OnMainServerUnavalableBehavior": "Auto",
    "PictureDecoration.PictureSize": "RealSize",
    "PictureDecoration.SkipOnInput": "auto",
    "PictureDecoration.ToolTipRepresentation": "Auto",
    "PictureDecoration.VerticalStretch": "auto",
    "PictureField.EditMode": "Enter",
    "PictureField.FileDragMode": "AsFileRef",
    "PictureField.FixingInTable": "None",
    "PictureField.FooterHorizontalAlign": "Auto",
    "PictureField.GroupHorizontalAlign": "Auto",
    "PictureField.GroupVerticalAlign": "Auto",
    "PictureField.HeaderHorizontalAlign": "Left",
    "PictureField.HorizontalAlign": "Auto",
    "PictureField.OnMainServerUnavalableBehavior": "Auto",
    "PictureField.PictureSize": "RealSize",
    "PictureField.SkipOnInput": "auto",
    "PictureField.TitleLocation": "Auto",
    "PictureField.ToolTipRepresentation": "Auto",
    "PictureField.VerticalAlign": "Auto",
    "PictureField.WarningOnEditRepresentation": "Auto",
    "PlannerField.EditMode": "Enter",
    "PlannerField.FixingInTable": "None",
    "PlannerField.FooterHorizontalAlign": "Auto",
    "PlannerField.GroupHorizontalAlign": "Auto",
    "PlannerField.GroupVerticalAlign": "Auto",
    "PlannerField.HeaderHorizontalAlign": "Left",
    "PlannerField.HorizontalAlign": "Auto",
    "PlannerField.OnMainServerUnavalableBehavior": "Auto",
    "PlannerField.SkipOnInput": "auto",
    "PlannerField.TitleLocation": "Auto",
    "PlannerField.ToolTipRepresentation": "Auto",
    "PlannerField.VerticalAlign": "Auto",
    "PlannerField.WarningOnEditRepresentation": "Auto",
    "Popup.GroupHorizontalAlign": "Auto",
    "Popup.GroupVerticalAlign": "Auto",
    "Popup.HorizontalStretch": "auto",
    "Popup.PlacementArea": "userCmds",
    "Popup.Representation": "Auto",
    "Popup.Shape": "Auto",
    "Popup.ShapeRepresentation": "Auto",
    "Popup.ToolTipRepresentation": "Auto",
    "Popup.VerticalStretch": "auto",
    "ProgressBarField.EditMode": "Enter",
    "ProgressBarField.FixingInTable": "None",
    "ProgressBarField.FooterHorizontalAlign": "Auto",
    "ProgressBarField.GroupHorizontalAlign": "Auto",
    "ProgressBarField.GroupVerticalAlign": "Auto",
    "ProgressBarField.HeaderHorizontalAlign": "Left",
    "ProgressBarField.HorizontalAlign": "Auto",
    "ProgressBarField.OnMainServerUnavalableBehavior": "Auto",
    "ProgressBarField.Orientation": "Horizontal",
    "ProgressBarField.Representation": "Smooth",
    "ProgressBarField.SkipOnInput": "auto",
    "ProgressBarField.TitleLocation": "Auto",
    "ProgressBarField.ToolTipRepresentation": "Auto",
    "ProgressBarField.VerticalAlign": "Auto",
    "ProgressBarField.WarningOnEditRepresentation": "Auto",
    "RadioButtonField.EditMode": "Enter",
    "RadioButtonField.EqualColumnsWidth": "auto",
    "RadioButtonField.FixingInTable": "None",
    "RadioButtonField.FooterHorizontalAlign": "Auto",
    "RadioButtonField.GroupHorizontalAlign": "Auto",
    "RadioButtonField.GroupVerticalAlign": "Auto",
    "RadioButtonField.HeaderHorizontalAlign": "Left",
    "RadioButtonField.HorizontalAlign": "Auto",
    "RadioButtonField.OnMainServerUnavalableBehavior": "Auto",
    "RadioButtonField.SkipOnInput": "auto",
    "RadioButtonField.TitleLocation": "Auto",
    "RadioButtonField.ToolTipRepresentation": "Auto",
    "RadioButtonField.VerticalAlign": "Auto",
    "RadioButtonField.WarningOnEditRepresentation": "Auto",
    "SearchControlAddition.GroupHorizontalAlign": "Auto",
    "SearchControlAddition.GroupVerticalAlign": "Auto",
    "SearchControlAddition.HorizontalStretch": "auto",
    "SearchControlAddition.PlacementArea": "userCmds",
    "SearchControlAddition.ToolTipRepresentation": "Auto",
    "SearchStringAddition.GroupHorizontalAlign": "Auto",
    "SearchStringAddition.GroupVerticalAlign": "Auto",
    "SearchStringAddition.HorizontalStretch": "auto",
    "SearchStringAddition.PlacementArea": "userCmds",
    "SearchStringAddition.ToolTipRepresentation": "Auto",
    "Settings.KeyType": "Auto",
    "SpreadSheetDocumentField.DrawingSelectionShowMode": "Auto",
    "SpreadSheetDocumentField.EditMode": "Enter",
    "SpreadSheetDocumentField.FixingInTable": "None",
    "SpreadSheetDocumentField.FooterHorizontalAlign": "Auto",
    "SpreadSheetDocumentField.GroupHorizontalAlign": "Auto",
    "SpreadSheetDocumentField.GroupVerticalAlign": "Auto",
    "SpreadSheetDocumentField.HeaderHorizontalAlign": "Left",
    "SpreadSheetDocumentField.HorizontalAlign": "Auto",
    "SpreadSheetDocumentField.OnMainServerUnavalableBehavior": "Auto",
    "SpreadSheetDocumentField.Output": "Auto",
    "SpreadSheetDocumentField.PointerType": "Special",
    "SpreadSheetDocumentField.SelectionShowMode": "Always",
    "SpreadSheetDocumentField.SkipOnInput": "auto",
    "SpreadSheetDocumentField.TitleLocation": "Auto",
    "SpreadSheetDocumentField.ToolTipRepresentation": "Auto",
    "SpreadSheetDocumentField.VerticalAlign": "Auto",
    "SpreadSheetDocumentField.ViewScalingMode": "Auto",
    "SpreadSheetDocumentField.WarningOnEditRepresentation": "Auto",
    "Table.AutoAddIncomplete": "auto",
    "Table.AutoMarkIncomplete": "auto",
    "Table.BehaviorOnHorizontalCompression": "Auto",
    "Table.CommandBarLocation": "Auto",
    "Table.CurrentRowUse": "Auto",
    "Table.FileDragMode": "AsFileRef",
    "Table.GroupHorizontalAlign": "Auto",
    "Table.GroupVerticalAlign": "Auto",
    "Table.HeightControlVariant": "Auto",
    "Table.HorizontalScrollBar": "AutoUse",
    "Table.InitialListView": "Auto",
    "Table.InitialTreeView": "NoExpand",
    "Table.OnMainServerUnavalableBehavior": "Auto",
    "Table.Output": "Auto",
    "Table.RefreshRequest": "None",
    "Table.Representation": "HierarchicalList",
    "Table.RowInputMode": "EndOfList",
    "Table.RowSelectionMode": "Cell",
    "Table.SearchControlLocation": "Auto",
    "Table.SearchOnInput": "Auto",
    "Table.SearchStringLocation": "Auto",
    "Table.SelectionMode": "MultiRow",
    "Table.SkipOnInput": "auto",
    "Table.TitleLocation": "None",
    "Table.ToolTipRepresentation": "Auto",
    "Table.VerticalScrollBar": "AutoUse",
    "Table.ViewStatusLocation": "Auto",
    "TextDocumentField.EditMode": "Enter",
    "TextDocumentField.FixingInTable": "None",
    "TextDocumentField.FooterHorizontalAlign": "Auto",
    "TextDocumentField.GroupHorizontalAlign": "Auto",
    "TextDocumentField.GroupVerticalAlign": "Auto",
    "TextDocumentField.HeaderHorizontalAlign": "Left",
    "TextDocumentField.HorizontalAlign": "Auto",
    "TextDocumentField.OnMainServerUnavalableBehavior": "Auto",
    "TextDocumentField.Output": "Auto",
    "TextDocumentField.SkipOnInput": "auto",
    "TextDocumentField.TitleLocation": "Auto",
    "TextDocumentField.ToolTipRepresentation": "Auto",
    "TextDocumentField.VerticalAlign": "Auto",
    "TextDocumentField.WarningOnEditRepresentation": "Auto",
    "TrackBarField.EditMode": "Enter",
    "TrackBarField.FixingInTable": "None",
    "TrackBarField.FooterHorizontalAlign": "Auto",
    "TrackBarField.GroupHorizontalAlign": "Auto",
    "TrackBarField.GroupVerticalAlign": "Auto",
    "TrackBarField.HeaderHorizontalAlign": "Left",
    "TrackBarField.HorizontalAlign": "Auto",
    "TrackBarField.MarkingAppearance": "BottomRight",
    "TrackBarField.OnMainServerUnavalableBehavior": "Auto",
    "TrackBarField.Orientation": "Horizontal",
    "TrackBarField.SkipOnInput": "auto",
    "TrackBarField.TitleLocation": "Auto",
    "TrackBarField.ToolTipRepresentation": "Auto",
    "TrackBarField.VerticalAlign": "Auto",
    "TrackBarField.WarningOnEditRepresentation": "Auto",
    "UsualGroup.Behavior": "Auto",
    "UsualGroup.ChildItemsWidth": "Auto",
    "UsualGroup.ChildrenAlign": "Auto",
    "UsualGroup.ControlRepresentation": "TitleHyperlink",
    "UsualGroup.CurrentRowUse": "Auto",
    "UsualGroup.Group": "HorizontalIfPossible",
    "UsualGroup.GroupHorizontalAlign": "Auto",
    "UsualGroup.GroupVerticalAlign": "Auto",
    "UsualGroup.HorizontalAlign": "Auto",
    "UsualGroup.HorizontalSpacing": "Auto",
    "UsualGroup.HorizontalStretch": "auto",
    "UsualGroup.Representation": "WeakSeparation",
    "UsualGroup.ThroughAlign": "Auto",
    "UsualGroup.ToolTipRepresentation": "Auto",
    "UsualGroup.VerticalAlign": "Auto",
    "UsualGroup.VerticalSpacing": "Auto",
    "UsualGroup.VerticalStretch": "auto",
    "ViewStatusAddition.GroupHorizontalAlign": "Auto",
    "ViewStatusAddition.GroupVerticalAlign": "Auto",
    "ViewStatusAddition.HorizontalLocation": "Auto",
    "ViewStatusAddition.HorizontalStretch": "auto",
    "ViewStatusAddition.PlacementArea": "userCmds",
    "ViewStatusAddition.ToolTipRepresentation": "Auto",
}

enum_scope_types = {
    'Attribute',
    'AutoCommandBar',
    'Button',
    'ButtonGroup',
    'CalendarField',
    'ChartField',
    'CheckBoxField',
    'Column',
    'ColumnGroup',
    'Command',
    'CommandBar',
    'ContextMenu',
    'ExtendedTooltip',
    'Form',
    'FormattedDocumentField',
    'GanttChartField',
    'GraphicalSchemaField',
    'HTMLDocumentField',
    'InputField',
    'LabelDecoration',
    'LabelField',
    'Page',
    'Pages',
    'PeriodField',
    'PictureDecoration',
    'PictureField',
    'PlannerField',
    'Popup',
    'ProgressBarField',
    'RadioButtonField',
    'SearchControlAddition',
    'SearchStringAddition',
    'Settings',
    'SpreadSheetDocumentField',
    'Table',
    'TextDocumentField',
    'TrackBarField',
    'UsualGroup',
    'ViewStatusAddition',
}

enum_input_synonyms = {
    "Command.Representation": {"PictureAndText": "TextPicture"},
    "Button.Representation": {"TextPicture": "PictureAndText"},
    "Popup.Representation": {"TextPicture": "PictureAndText"},
    "Table.SelectionMode": {"Single": "SingleRow", "Multiple": "MultiRow"},
    "CalendarField.SelectionMode": {"SingleRow": "Single", "MultiRow": "Multiple"},
}

obj_type = None

CHILD_TAG_ORDER = {
    "AutoCommandBar": "HorizontalAlign Autofill ChildItems",
    "Button": "Type Visible TitleHeight UserVisible Representation DefaultButton SkipOnInput Enabled DefaultItem Width AutoMaxWidth MaxWidth Height AutoMaxHeight HorizontalStretch MaxHeight VerticalStretch GroupHorizontalAlign Check GroupVerticalAlign CommandName Parameter DataPath TextColor BackColor BorderColor Font Picture Title Shape ToolTipRepresentation RepresentationInContextMenu ShapeRepresentation PictureLocation LocationInCommandBar CommandUniqueness ExtendedTooltip",
    "ButtonGroup": "EnableContentChange Visible Title GroupVerticalAlign ToolTip HorizontalStretch GroupHorizontalAlign ToolTipRepresentation CommandSource Representation VerticalStretch ExtendedTooltip ChildItems",
    "CalendarField": "DataPath SkipOnInput Title TitleLocation ToolTip ToolTipRepresentation Width AutoMaxWidth Height HorizontalStretch SelectionMode ShowCurrentDate ShowMonthsPanel WidthInMonths HeightInMonths ContextMenu ExtendedTooltip Events",
    "ChartField": "DataPath Enabled Title TitleFont Visible TitleLocation GroupHorizontalAlign Width AutoMaxWidth MaxHeight MaxWidth Height AutoMaxHeight HorizontalStretch VerticalStretch ContextMenu ExtendedTooltip Events",
    "CheckBoxField": "DataPath Visible Enabled UserVisible DefaultItem ReadOnly SkipOnInput Title TitleTextColor TitleFont TitleLocation TitleHeight ToolTip FooterHorizontalAlign HorizontalAlign ToolTipRepresentation Shortcut GroupHorizontalAlign VerticalAlign GroupVerticalAlign WarningOnEditRepresentation WarningOnEdit EditMode AutoCellHeight CellHyperlink FixingInTable ShowInHeader FooterDataPath HeaderPicture HeaderHorizontalAlign ShowInFooter CheckBoxType EditFormat ItemHeight ItemTitleHeight ItemWidth EqualItemsWidth ThreeState ContextMenu ExtendedTooltip Events",
    "ColumnGroup": "Visible Enabled ReadOnly UserVisible EnableContentChange Title GroupVerticalAlign TitleFont TitleTextColor ToolTip ToolTipRepresentation Width Height HorizontalStretch GroupHorizontalAlign VerticalStretch Group ShowTitle ShowInHeader HeaderDataPath HeaderHorizontalAlign HeaderFormat HeaderPicture FixingInTable ExtendedTooltip ChildItems",
    "CommandBar": "Enabled Visible EnableContentChange Title ToolTip ToolTipRepresentation Width Height HorizontalStretch VerticalStretch GroupHorizontalAlign GroupVerticalAlign HorizontalLocation CommandSource ExtendedTooltip ChildItems",
    "FormattedDocumentField": "DataPath DefaultItem Enabled ReadOnly SkipOnInput Title TitleLocation CommandSet Font ToolTip EditMode Width AutoMaxWidth Height AutoMaxHeight BorderColor HorizontalStretch MaxWidth ContextMenu ExtendedTooltip Events",
    "GanttChartField": "DataPath DefaultItem TitleLocation Width Height HorizontalStretch VerticalStretch ContextMenu ExtendedTooltip Table Events",
    "GraphicalSchemaField": "DataPath DefaultItem ReadOnly Title TitleLocation WarningOnEditRepresentation Width Height Edit ContextMenu ExtendedTooltip Events",
    "HTMLDocumentField": "DataPath DefaultItem Enabled ReadOnly SkipOnInput Title TitleTextColor TitleFont TitleLocation ToolTipRepresentation Visible WarningOnEditRepresentation Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch VerticalStretch Output BorderColor ContextMenu ExtendedTooltip Events",
    "InputField": "DataPath Visible UserVisible DefaultItem Enabled ReadOnly SkipOnInput Title TitleBackColor TitleTextColor TitleFont TitleLocation TitleHeight ToolTip ToolTipRepresentation WarningOnEditRepresentation WarningOnEdit Shortcut HorizontalAlign VerticalAlign GroupHorizontalAlign GroupVerticalAlign EditMode CellHyperlink FixingInTable AutoCellHeight ShowInHeader HeaderHorizontalAlign HeaderPicture ShowInFooter FooterDataPath FooterText FooterTextColor FooterFont FooterHorizontalAlign FooterPicture Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch AllowInputEmptyMultipleValues MultipleValuesFont MultipleValuesTextColor MultipleValuesBackColor VerticalStretch Wrap MarkNegatives PasswordMode MultiLine ExtendedEdit DropListButton ChoiceButton ChoiceButtonRepresentation ClearButton SpinButton OpenButton CreateButton Mask ListChoiceMode ExtendedEditMultipleValues AutoChoiceIncomplete Format MultipleValuePictureShape QuickChoice ChoiceFoldersAndItems EditFormat AutoMarkIncomplete ChooseType AutoShowOpenButtonMode IncompleteChoiceMode ShowCheckBoxesInDropList MultipleValueDataPath MultipleValuePictureDataPath MultipleValuePresentDataPath SpellCheckingOnTextInput TypeDomainEnabled TextEdit AvailableTypes ChoiceForm ChoiceParameterLinks ChoiceParameters EditTextUpdate MinValue ChoiceButtonPicture MaxValue ChoiceList AutoCorrectionOnTextInput AutoShowClearButtonMode ChoiceListButton ChoiceListHeight DropListWidth TextColor BackColor BorderColor Font HeightControlVariant SpecialTextInputMode InputHint ChoiceHistoryOnInput TypeLink ContextMenu ExtendedTooltip Events",
    "LabelDecoration": "UserVisible Visible Enabled Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch VerticalStretch SkipOnInput TextColor Font Shortcut Title ToolTip ToolTipRepresentation GroupHorizontalAlign GroupVerticalAlign Hyperlink HorizontalAlign VerticalAlign BackColor BorderColor Border TitleHeight ContextMenu ExtendedTooltip Events",
    "LabelField": "DataPath Visible Enabled UserVisible DefaultItem ReadOnly SkipOnInput Title TitleTextColor TitleFont TitleLocation TitleHeight ToolTip ToolTipRepresentation HorizontalAlign VerticalAlign GroupHorizontalAlign GroupVerticalAlign WarningOnEditRepresentation WarningOnEdit EditMode FixingInTable CellHyperlink AutoCellHeight FooterText ShowInHeader HeaderHorizontalAlign FooterDataPath HeaderPicture ShowInFooter FooterHorizontalAlign Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch MarkNegatives VerticalStretch Format Border BorderColor Hiperlink PasswordMode TextColor BackColor Font ContextMenu ExtendedTooltip Events",
    "Page": "Visible Enabled ReadOnly EnableContentChange UserVisible Title GroupVerticalAlign Shortcut TitleTextColor TitleFont ToolTip ToolTipRepresentation Width Height HorizontalStretch VerticalStretch ChildrenAlign Picture Format Group ChildItemsWidth HorizontalSpacing VerticalSpacing HorizontalAlign VerticalAlign ShowTitle BackColor TitleDataPath ScrollOnCompress ExtendedTooltip ChildItems",
    "Pages": "Enabled ReadOnly EnableContentChange UserVisible Visible Title TitleFont ToolTip ToolTipRepresentation Width Height HorizontalStretch VerticalStretch GroupHorizontalAlign GroupVerticalAlign PagesRepresentation CurrentRowUse ExtendedTooltip Events ChildItems",
    "PeriodField": "DataPath TitleLocation ContextMenu ExtendedTooltip",
    "PictureDecoration": "Enabled Visible Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch VerticalStretch SkipOnInput TextColor Font Title ToolTip ToolTipRepresentation GroupHorizontalAlign GroupVerticalAlign Hyperlink PictureSize Zoomable ImageScale NonselectedPictureText EnableStartDrag EnableDrag Picture BorderColor Border FileDragMode ContextMenu ExtendedTooltip Events",
    "PictureField": "DataPath TitleBackColor UserVisible Visible Enabled ReadOnly SkipOnInput Title TitleTextColor TitleLocation TitleHeight ToolTip GroupHorizontalAlign GroupVerticalAlign Shortcut ToolTipRepresentation HorizontalAlign WarningOnEditRepresentation EditMode AutoCellHeight FixingInTable CellHyperlink ShowInHeader FooterDataPath HeaderPicture FooterText HeaderHorizontalAlign ShowInFooter FooterHorizontalAlign Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch VerticalStretch PictureSize Zoomable Hyperlink NonselectedPictureText EnableDrag TextColor ValuesPicture BorderColor Border Font FileDragMode ContextMenu ExtendedTooltip Events",
    "PlannerField": "DataPath TitleLocation ContextMenu ExtendedTooltip Events",
    "Popup": "UserVisible Visible EnableContentChange Title Shape TitleTextColor TitleFont ToolTip ToolTipRepresentation VerticalStretch Width HorizontalStretch Picture CommandSource Representation BackColor ShapeRepresentation BorderColor ExtendedTooltip ChildItems",
    "ProgressBarField": "DataPath Title Visible ReadOnly TitleLocation ToolTip ToolTipRepresentation Width AutoMaxHeight AutoMaxWidth HorizontalStretch MaxValue ShowPercent ContextMenu ExtendedTooltip",
    "RadioButtonField": "DataPath DefaultItem Enabled SkipOnInput UserVisible Visible ReadOnly Title TitleTextColor TitleFont TitleLocation FooterHorizontalAlign TitleHeight ToolTip ToolTipRepresentation EditMode GroupHorizontalAlign Shortcut VerticalAlign GroupVerticalAlign WarningOnEditRepresentation WarningOnEdit RadioButtonType ItemHeight ItemTitleHeight ItemWidth ColumnsCount EqualColumnsWidth ChoiceList Font TextColor ContextMenu ExtendedTooltip Events",
    "SpreadSheetDocumentField": "DataPath Enabled ReadOnly SkipOnInput UserVisible Visible DefaultItem Title TitleLocation DrawingSelectionShowMode FooterHorizontalAlign GroupHorizontalAlign ToolTip ToolTipRepresentation CommandSet Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HorizontalStretch VerticalStretch ShowGrid ShowHeaders VerticalScrollBar HorizontalScrollBar Protection SelectionShowMode Edit Output PointerType ShowGroups EnableStartDrag EnableDrag BorderColor ShowCellNames ShowRowAndColumnNames ViewScalingMode ContextMenu ExtendedTooltip Events",
    "Table": "Representation Visible UserVisible TitleLocation CommandBarLocation Autofill Enabled TitleHeight ReadOnly SkipOnInput DefaultItem ChangeRowSet ChangeRowOrder Width AutoMaxWidth MaxWidth Height AutoMaxHeight MaxHeight HeightInTableRows HeightControlVariant AutoMaxRowsCount MaxRowsCount ChoiceMode MultipleChoice RowInputMode SelectionMode RowSelectionMode Header FooterHeight HeaderHeight Footer HorizontalScrollBar VerticalScrollBar HorizontalLines VerticalLines UseAlternationRowColor AutoInsertNewRow AutoAddIncomplete AutoMarkIncomplete SearchOnInput InitialListView InitialTreeView HorizontalStretch Output VerticalStretch EnableStartDrag EnableDrag FileDragMode DataPath Font RowPictureDataPath RowsPicture BackColor BorderColor TextColor Title BehaviorOnHorizontalCompression GroupVerticalAlign Shortcut TitleTextColor TitleFont CommandSet ToolTip ToolTipRepresentation SearchStringLocation ViewStatusLocation SearchControlLocation GroupHorizontalAlign CurrentRowUse RefreshRequest AutoRefresh AutoRefreshPeriod Period ChoiceFoldersAndItems RestoreCurrentRow RowFilter TopLevelParent ShowRoot AllowRootChoice UpdateOnDataChange UserSettingsGroup AllowGettingCurrentRowURL ViewMode SettingsNamedItemDetailedRepresentation ContextMenu AutoCommandBar ExtendedTooltip SearchStringAddition ViewStatusAddition SearchControlAddition Events ChildItems",
    "TextDocumentField": "DataPath DefaultItem ReadOnly Title TitleFont TitleLocation EditMode ToolTip Width AutoMaxWidth Font MaxWidth Height AutoMaxHeight ContextMenu ExtendedTooltip Events",
    "TrackBarField": "DataPath Title TitleLocation HorizontalAlign ToolTip ToolTipRepresentation Width AutoMaxWidth HorizontalStretch MaxWidth Height AutoMaxHeight MinValue MarkingAppearance MaxValue LargeStep Step MarkingStep ContextMenu ExtendedTooltip Events",
    "UsualGroup": "UserVisible Visible Enabled ReadOnly EnableContentChange Title TitleTextColor TitleFont ToolTip ToolTipRepresentation Shortcut Width Height HorizontalStretch VerticalStretch GroupHorizontalAlign GroupVerticalAlign Group ChildrenAlign HorizontalSpacing VerticalSpacing HorizontalAlign VerticalAlign Behavior CollapsedRepresentationTitle Collapsed ControlRepresentation Representation CurrentRowUse Format ShowLeftMargin United ChildItemsWidth ShowTitle BackColor ThroughAlign TitleDataPath ExtendedTooltip Events ChildItems",
}

CHILD_RANK = {t: {c: i for i, c in enumerate(v.split(" "))} for t, v in CHILD_TAG_ORDER.items()}

_TAG_OPEN_RE = re.compile(r'^(\t*)<([A-Za-z_][\w.:-]*)(?=[\s/>])')

_DP_PERIOD_VARIANTS = {"Custom","Today","ThisWeek","ThisTenDays","ThisMonth","ThisQuarter","ThisHalfYear","ThisYear","FromBeginningOfThisWeek","FromBeginningOfThisTenDays","FromBeginningOfThisMonth","FromBeginningOfThisQuarter","FromBeginningOfThisHalfYear","FromBeginningOfThisYear","LastWeek","LastTenDays","LastMonth","LastQuarter","LastHalfYear","LastYear","NextDay","NextWeek","NextTenDays","NextMonth","NextQuarter","NextHalfYear","NextYear","TillEndOfThisWeek","TillEndOfThisTenDays","TillEndOfThisMonth","TillEndOfThisQuarter","TillEndOfThisHalfYear","TillEndOfThisYear"}

PROP_MAP = {
    "autoTitle": "AutoTitle",
    "windowOpeningMode": "WindowOpeningMode",
    "commandBarLocation": "CommandBarLocation",
    "saveDataInSettings": "SaveDataInSettings",
    "autoSaveDataInSettings": "AutoSaveDataInSettings",
    "autoTime": "AutoTime",
    "usePostingMode": "UsePostingMode",
    "repostOnWrite": "RepostOnWrite",
    "autoURL": "AutoURL",
    "autoFillCheck": "AutoFillCheck",
    "customizable": "Customizable",
    "enterKeyBehavior": "EnterKeyBehavior",
    "verticalScroll": "VerticalScroll",
    "scalingMode": "ScalingMode",
    "useForFoldersAndItems": "UseForFoldersAndItems",
    "reportResult": "ReportResult",
    "detailsData": "DetailsData",
    "reportFormType": "ReportFormType",
    "autoShowState": "AutoShowState",
    "width": "Width",
    "height": "Height",
    "group": "Group",
}

FORM_ROOT_TAG_ORDER = 'Title Width Height WindowOpeningMode EnterKeyBehavior AutoSaveDataInSettings SaveDataInSettings SaveWindowSettings SettingsStorage AutoTitle AutoURL Group HorizontalAlign ChildItemsWidth VerticalAlign HorizontalSpacing VerticalSpacing AutoFillCheck Customizable Enabled ChildrenAlign CommandBarLocation VerticalScroll ScalingMode ConversationsRepresentation MobileDeviceCommandBarContent CommandSet AutoTime UsePostingMode RepostOnWrite ReportResult DetailsData ReportFormType ShowTitle ShowCloseButton GroupList CollapseItemsByImportanceVariant UseForFoldersAndItems VariantAppearance AutoShowState CustomSettingsFolder ReportResultViewMode ViewModeApplicationOnSetReportResult Scale AutoCommandBar Events ChildItems Attributes Commands Parameters CommandInterface BaseForm'

def esc_xml(s):
    # Эскейп ЗНАЧЕНИЯ АТРИБУТА: & < > и кавычка — внутри "..." литеральная " невалидна.
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


def esc_xml_text(s):
    # Экранирование ТЕКСТА элемента (<v8:content>, <Value>): только & < > .
    # Кавычки/апострофы в тексте 1С не экранирует (пишет литерально) — &quot; ломал бы раундтрип.
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def di_attr(el):
    # DisplayImportance — атрибут открывающего тега элемента (адаптивная важность). "" если нет.
    if isinstance(el, dict) and el.get('displayImportance'):
        di = normalize_enum_value('DisplayImportance', str(el["displayImportance"]))
        return f' DisplayImportance="{esc_xml(di)}"'
    return ''


# Базовая директория для @file-ссылок в query динсписка (устанавливается в main)
# Без -JsonPath (режим по метаданным объекта) запросов во входе нет, но база пути должна
# оставаться валидной — как и в PS-порте, где в этой ветке берётся текущий каталог.


def resolve_text_from_file(val, base_dir):
    if not val.startswith("@"):
        return val
    file_path = val[1:]
    if os.path.isabs(file_path):
        candidates = [file_path]
    else:
        candidates = [
            os.path.join(base_dir, file_path),
            os.path.join(os.getcwd(), file_path),
        ]
    for c in candidates:
        if os.path.exists(c):
            with open(c, 'r', encoding='utf-8-sig') as f:
                return f.read().rstrip()
    print(f"Файл значения не найден: {file_path} (искали: {', '.join(candidates)})", file=sys.stderr)
    sys.exit(1)


def emit_ml_items(lines, indent, val):
    # строка → один ru-элемент; объект {lang: text} → по элементу на язык
    if isinstance(val, dict):
        for k, v in val.items():
            lines.append(f"{indent}<v8:item>")
            lines.append(f"{indent}\t<v8:lang>{k}</v8:lang>")
            lines.append(f"{indent}\t<v8:content>{esc_xml_text(str(v))}</v8:content>")
            lines.append(f"{indent}</v8:item>")
    else:
        lines.append(f"{indent}<v8:item>")
        lines.append(f"{indent}\t<v8:lang>ru</v8:lang>")
        lines.append(f"{indent}\t<v8:content>{esc_xml_text(str(val))}</v8:content>")
        lines.append(f"{indent}</v8:item>")


def emit_mltext(lines, indent, tag, text, xsi_type=None):
    attr = f' xsi:type="{xsi_type}"' if xsi_type else ''
    if not text:
        lines.append(f"{indent}<{tag}{attr}/>")
        return
    lines.append(f"{indent}<{tag}{attr}>")
    emit_ml_items(lines, f"{indent}\t", text)
    lines.append(f"{indent}</{tag}>")


def emit_us_presentation(lines, indent, tag, val):
    # <dcsset:userSettingPresentation>: плоская строка → xsi:type="xs:string"; мультиязычный → v8:LocalStringType
    if val is None:
        return
    if isinstance(val, str):
        lines.append(f'{indent}<{tag} xsi:type="xs:string">{esc_xml_text(val)}</{tag}>')
    else:
        emit_mltext(lines, indent, tag, val, xsi_type='v8:LocalStringType')


# Каноничные GUID пустых контейнеров ListSettings (умолчание платформы, ~90% форм).


def new_uuid():
    return str(uuid.uuid4())


# ─────────────────────────────────────────────────────────────────────────────
# Настройки компоновщика ListSettings: filter/order/conditionalAppearance.
# Грамматика DSL и эмиссия dcsset скопированы из skd-compile (навыки автономны).
# ─────────────────────────────────────────────────────────────────────────────


def parse_filter_shorthand(s):
    result = {'field': '', 'op': 'Equal', 'value': None, 'use': True,
              'userSettingID': None, 'viewMode': None, 'presentation': None}
    if re.search(r'@user', s):
        result['userSettingID'] = 'auto'
        s = re.sub(r'\s*@user', '', s)
    if re.search(r'@off', s):
        result['use'] = False
        s = re.sub(r'\s*@off', '', s)
    if re.search(r'@quickAccess', s):
        result['viewMode'] = 'QuickAccess'
        s = re.sub(r'\s*@quickAccess', '', s)
    if re.search(r'@normal', s):
        result['viewMode'] = 'Normal'
        s = re.sub(r'\s*@normal', '', s)
    if re.search(r'@inaccessible', s):
        result['viewMode'] = 'Inaccessible'
        s = re.sub(r'\s*@inaccessible', '', s)
    s = s.strip()
    op_patterns = ['<>', '>=', '<=', '=', '>', '<',
                   r'notIn\b', r'in\b', r'inHierarchy\b', r'inListByHierarchy\b',
                   r'notContains\b', r'contains\b', r'notBeginsWith\b', r'beginsWith\b',
                   r'notLike\b', r'like\b', r'неподобно\b', r'подобно\b',
                   r'notFilled\b', r'filled\b']
    op_joined = '|'.join(op_patterns)
    m = re.match(r'^(.+?)\s+(' + op_joined + r')\s*(.*)?$', s, re.IGNORECASE)
    if m:
        result['field'] = m.group(1).strip()
        result['op'] = m.group(2).strip()
        val_part = m.group(3).strip() if m.group(3) else ''
        if val_part and val_part != '_':
            if val_part == 'true' or val_part == 'false':
                result['value'] = (val_part == 'true')
                result['valueType'] = 'xs:boolean'
            elif re.match(r'^\d{4}-\d{2}-\d{2}T', val_part):
                # дата без valueType → emit_filter_item выведет StandardBeginningDate Custom (дефолт даты в фильтре)
                result['value'] = val_part
            elif re.match(r'^\d+(\.\d+)?$', val_part):
                result['value'] = val_part
                result['valueType'] = 'xs:decimal'
            elif re.match(r'^(Перечисление|Справочник|ПланСчетов|Документ|ПланВидовХарактеристик|ПланВидовРасчета|БизнесПроцесс|Задача|ПланОбмена|Enum|Catalog|Document|ChartOfAccounts|ChartOfCharacteristicTypes|ChartOfCalculationTypes|BusinessProcess|Task|ExchangePlan)\.[^.]+\.[^.]+', val_part):
                result['value'] = val_part
                result['valueType'] = 'dcscor:DesignTimeValue'
            else:
                result['value'] = val_part
                result['valueType'] = 'xs:string'
    else:
        result['field'] = s
    return result


def _value_type_for(v, explicit=None):
    if explicit:
        return explicit
    if isinstance(v, bool):
        return 'xs:boolean'
    if isinstance(v, (int, float)):
        return 'xs:decimal'
    vs = str(v)
    if re.match(r'^\d{4}-\d{2}-\d{2}T', vs):
        return 'xs:dateTime'
    if re.match(r'^-?\d+(\.\d+)?$', vs):
        return 'xs:decimal'
    if _REF_TYPE_RE.match(vs):
        return 'dcscor:DesignTimeValue'
    return 'xs:string'


# Значение типа v8:Type (напр. тип «Неопределено» = <prefix>:Undefined) ссылается на тип
# платформы из namespace http://v8.1c.ru/8.2/data/types — платформа объявляет его ЛОКАЛЬНО
# на теге значения (префикс авто: d6p1/d8p1/dN…). Без объявления QName битый.


def _value_type_ns_attr(value_type, value):
    if value_type == 'v8:Type':
        m = re.match(r'^([A-Za-z]\w*):', str(value))
        if m and m.group(1) not in ('xs', 'cfg', 'v8', 'v8ui', 'ent', 'dcscor', 'dcsset', 'dcssch'):
            return f' xmlns:{m.group(1)}="http://v8.1c.ru/8.2/data/types"'
    return ''


def emit_filter_item(lines, item, indent):
    if item.get('group'):
        g = str(item['group'])
        group_type = {'And': 'AndGroup', 'Or': 'OrGroup', 'Not': 'NotGroup'}.get(g, g + 'Group')
        lines.append(f'{indent}<dcsset:item xsi:type="dcsset:FilterItemGroup">')
        if (not get_dsl_bool(item, ['use'], True)):
            lines.append(f'{indent}\t<dcsset:use>false</dcsset:use>')   # группа отключена (перед groupType)
        lines.append(f'{indent}\t<dcsset:groupType>{group_type}</dcsset:groupType>')
        if item.get('items'):
            for sub in item['items']:
                if isinstance(sub, str):
                    parsed = parse_filter_shorthand(sub)
                    obj = {'field': parsed['field'], 'op': parsed['op']}
                    if not get_dsl_bool(parsed, ['use'], True):
                        obj['use'] = False
                    if parsed['value'] is not None:
                        obj['value'] = parsed['value']
                    if parsed.get('valueType'):
                        obj['valueType'] = parsed['valueType']
                    if parsed.get('userSettingID'):
                        obj['userSettingID'] = parsed['userSettingID']
                    if parsed.get('viewMode'):
                        obj['viewMode'] = parsed['viewMode']
                    sub = obj
                emit_filter_item(lines, sub, f'{indent}\t')
        if item.get('presentation'):
            emit_us_presentation(lines, f'{indent}\t', 'dcsset:presentation', item['presentation'])
        if item.get('viewMode'):
            lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(item["viewMode"]))}</dcsset:viewMode>')
        if item.get('userSettingID'):
            guid = new_uuid() if str(item['userSettingID']) == 'auto' else str(item['userSettingID'])
            lines.append(f'{indent}\t<dcsset:userSettingID>{esc_xml_text(guid)}</dcsset:userSettingID>')
        if item.get('userSettingPresentation'):
            emit_us_presentation(lines, f'{indent}\t', 'dcsset:userSettingPresentation', item['userSettingPresentation'])
        lines.append(f'{indent}</dcsset:item>')
        return

    lines.append(f'{indent}<dcsset:item xsi:type="dcsset:FilterItemComparison">')
    if (not get_dsl_bool(item, ['use'], True)):
        lines.append(f'{indent}\t<dcsset:use>false</dcsset:use>')
    lines.append(f'{indent}\t<dcsset:left xsi:type="dcscor:Field">{esc_xml_text(str(item.get("field", "")))}</dcsset:left>')
    # Регистронезависимый лукап (зеркало PS): Like/LIKE/ПОДОБНО → канон; иначе — как есть
    comp_type = _COMPARISON_TYPES_CI.get(str(item.get('op')).lower())
    if not comp_type:
        comp_type = str(item.get('op'))
    lines.append(f'{indent}\t<dcsset:comparisonType>{esc_xml_text(comp_type)}</dcsset:comparisonType>')
    val = item.get('value')
    if isinstance(val, list):
        if len(val) == 0:
            lines.append(f'{indent}\t<dcsset:right xsi:type="v8:ValueListType">')
            lines.append(f'{indent}\t\t<v8:valueType/>')
            lines.append(f'{indent}\t\t<v8:lastId xsi:type="xs:decimal">-1</v8:lastId>')
            lines.append(f'{indent}\t</dcsset:right>')
        else:
            for v in val:
                vt = _value_type_for(v, item.get('valueType'))
                v_str = str(v).lower() if isinstance(v, bool) else esc_xml_text(normalize_design_time_value(v) if vt == 'dcscor:DesignTimeValue' else str(v))
                ns_attr = _value_type_ns_attr(vt, v)
                lines.append(f'{indent}\t<dcsset:right{ns_attr} xsi:type="{vt}">{v_str}</dcsset:right>')
    elif val is not None and (
            re.search(r'Standard(Beginning|End)Date$', str(item.get('valueType') or '')) or
            (not item.get('valueType') and isinstance(val, str) and re.match(r'^\d{4}-\d{2}-\d{2}T', val))):
        # Стандартная дата начала/окончания. Формы: объект {variant, date?} (Custom несёт <v8:date>);
        # строка-вариант "BeginningOfThisDay" (именованный без даты); голая ISO-дата без valueType —
        # шорткат для Custom+date (дата в фильтре почти всегда SBD Custom, корпус 268 vs 2 xs:dateTime).
        sd_type = re.sub(r'^v8:', '', str(item['valueType'])) if item.get('valueType') else 'StandardBeginningDate'
        if isinstance(val, dict):
            variant = str(val.get('variant', '')); date_v = val.get('date')
        elif isinstance(val, str) and re.match(r'^\d{4}-\d{2}-\d{2}T', val):
            variant = 'Custom'; date_v = val
        else:
            variant = str(val); date_v = None
        lines.append(f'{indent}\t<dcsset:right xsi:type="v8:{sd_type}">')
        lines.append(f'{indent}\t\t<v8:variant xsi:type="v8:{sd_type}Variant">{esc_xml_text(variant)}</v8:variant>')
        if date_v is not None:
            lines.append(f'{indent}\t\t<v8:date>{esc_xml_text(str(date_v))}</v8:date>')
        lines.append(f'{indent}\t</dcsset:right>')
    elif str(val) == '_':
        # "_" — маркер пустого значения: платформа эмитит пустой self-closing <dcsset:right>
        # (напр. <dcsset:right xsi:type="dcscor:Field"/> — сравнение с незаданным полем).
        vt = str(item['valueType']) if item.get('valueType') else 'xs:string'
        lines.append(f'{indent}\t<dcsset:right xsi:type="{vt}"/>')
    elif val is not None:
        vt = _value_type_for(val, item.get('valueType'))
        v_str = str(val).lower() if isinstance(val, bool) else esc_xml_text(normalize_design_time_value(val) if vt == 'dcscor:DesignTimeValue' else str(val))
        ns_attr = _value_type_ns_attr(vt, val)
        lines.append(f'{indent}\t<dcsset:right{ns_attr} xsi:type="{vt}">{v_str}</dcsset:right>')
    if item.get('presentation'):
        emit_us_presentation(lines, f'{indent}\t', 'dcsset:presentation', item['presentation'])
    if item.get('viewMode'):
        lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(item["viewMode"]))}</dcsset:viewMode>')
    if item.get('userSettingID'):
        uid = new_uuid() if str(item['userSettingID']) == 'auto' else str(item['userSettingID'])
        lines.append(f'{indent}\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
    if item.get('userSettingPresentation'):
        emit_us_presentation(lines, f'{indent}\t', 'dcsset:userSettingPresentation', item['userSettingPresentation'])
    lines.append(f'{indent}</dcsset:item>')


def emit_filter(lines, items, indent, block_view_mode=None, block_user_setting_id=None, block_user_setting_presentation=None):
    has_items = bool(items) and len(items) > 0
    has_block_meta = (block_view_mode is not None) or (block_user_setting_id is not None) or (block_user_setting_presentation is not None)
    if not has_items and not has_block_meta:
        return
    lines.append(f'{indent}<dcsset:filter>')
    for item in (items or []):
        if isinstance(item, str):
            parsed = parse_filter_shorthand(item)
            obj = {'field': parsed['field'], 'op': parsed['op']}
            if not get_dsl_bool(parsed, ['use'], True):
                obj['use'] = False
            if parsed['value'] is not None:
                obj['value'] = parsed['value']
            if parsed.get('valueType'):
                obj['valueType'] = parsed['valueType']
            if parsed.get('userSettingID'):
                obj['userSettingID'] = parsed['userSettingID']
            if parsed.get('viewMode'):
                obj['viewMode'] = parsed['viewMode']
            emit_filter_item(lines, obj, f'{indent}\t')
        else:
            emit_filter_item(lines, item, f'{indent}\t')
    if block_view_mode is not None:
        lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(block_view_mode))}</dcsset:viewMode>')
    if block_user_setting_id is not None:
        uid = new_uuid() if str(block_user_setting_id) == 'auto' else str(block_user_setting_id)
        lines.append(f'{indent}\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
    if block_user_setting_presentation is not None:
        emit_us_presentation(lines, f'{indent}\t', 'dcsset:userSettingPresentation', block_user_setting_presentation)
    lines.append(f'{indent}</dcsset:filter>')


def emit_order(lines, items, indent, skip_auto=False, block_view_mode=None, block_user_setting_id=None, block_user_setting_presentation=None):
    has_items = bool(items) and len(items) > 0
    has_block_meta = (block_view_mode is not None) or (block_user_setting_id is not None) or (block_user_setting_presentation is not None)
    if not has_items and not has_block_meta:
        return
    lines.append(f'{indent}<dcsset:order>')
    for item in (items or []):
        if isinstance(item, str):
            if item == 'Auto':
                if not skip_auto:
                    lines.append(f'{indent}\t<dcsset:item xsi:type="dcsset:OrderItemAuto"/>')
            else:
                parts = re.split(r'\s+', item)
                field = parts[0]
                direction = 'Asc'
                if len(parts) > 1 and re.match(r'(?i)^(desc|убыв)', parts[1]):
                    direction = 'Desc'
                elif len(parts) > 1 and re.match(r'(?i)^(asc|возр)', parts[1]):
                    direction = 'Asc'
                lines.append(f'{indent}\t<dcsset:item xsi:type="dcsset:OrderItemField">')
                lines.append(f'{indent}\t\t<dcsset:field>{esc_xml_text(field)}</dcsset:field>')
                lines.append(f'{indent}\t\t<dcsset:orderType>{direction}</dcsset:orderType>')
                lines.append(f'{indent}\t</dcsset:item>')
        else:
            if item.get('field') == 'Auto' or item.get('type') == 'auto':
                if not skip_auto:
                    lines.append(f'{indent}\t<dcsset:item xsi:type="dcsset:OrderItemAuto"/>')
                continue
            direction = str(item['direction']) if item.get('direction') else 'Asc'
            if re.match(r'(?i)^(desc|убыв)', direction):
                direction = 'Desc'
            elif re.match(r'(?i)^(asc|возр)', direction):
                direction = 'Asc'
            lines.append(f'{indent}\t<dcsset:item xsi:type="dcsset:OrderItemField">')
            if (not get_dsl_bool(item, ['use'], True)):
                lines.append(f'{indent}\t\t<dcsset:use>false</dcsset:use>')
            lines.append(f'{indent}\t\t<dcsset:field>{esc_xml_text(str(item.get("field", "")))}</dcsset:field>')
            lines.append(f'{indent}\t\t<dcsset:orderType>{direction}</dcsset:orderType>')
            if item.get('viewMode'):
                lines.append(f'{indent}\t\t<dcsset:viewMode>{esc_xml_text(str(item["viewMode"]))}</dcsset:viewMode>')
            lines.append(f'{indent}\t</dcsset:item>')
    if block_view_mode is not None:
        lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(block_view_mode))}</dcsset:viewMode>')
    if block_user_setting_id is not None:
        uid = new_uuid() if str(block_user_setting_id) == 'auto' else str(block_user_setting_id)
        lines.append(f'{indent}\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
    if block_user_setting_presentation is not None:
        emit_us_presentation(lines, f'{indent}\t', 'dcsset:userSettingPresentation', block_user_setting_presentation)
    lines.append(f'{indent}</dcsset:order>')


def emit_appearance_value(lines, key, val, indent):
    lines.append(f'{indent}<dcscor:item xsi:type="dcsset:SettingsParameterValue">')

    def _has_key(o, k):
        return isinstance(o, dict) and (k in o)

    def _get(o, k):
        return o.get(k) if isinstance(o, dict) else None

    is_top_level_line = _has_key(val, '@type') and (str(_get(val, '@type')) == 'Line')
    use_wrapper = False
    inner_val = val
    nested_items = None
    if is_top_level_line:
        if _has_key(val, 'use') and (not to_dsl_bool(_get(val, 'use'), 'use', True)):
            use_wrapper = True
        if _has_key(val, 'items'):
            nested_items = _get(val, 'items')
    elif _has_key(val, 'value') and isinstance(val, dict):
        inner_val = _get(val, 'value')
        if _has_key(val, 'use') and (not to_dsl_bool(_get(val, 'use'), 'use', True)):
            use_wrapper = True
        if _has_key(val, 'items'):
            nested_items = _get(val, 'items')
    if use_wrapper:
        lines.append(f'{indent}\t<dcscor:use>false</dcscor:use>')
    lines.append(f'{indent}\t<dcscor:parameter>{esc_xml_text(key)}</dcscor:parameter>')

    is_font_dict = isinstance(inner_val, dict) and inner_val.get('@type') is not None and str(inner_val.get('@type')) == 'Font'
    is_line_dict = _has_key(inner_val, '@type') and (str(_get(inner_val, '@type')) == 'Line')
    is_dict = isinstance(inner_val, dict)
    if is_line_dict:
        lw = _get(inner_val, 'width') if _has_key(inner_val, 'width') else 0
        lg = ('true' if _get(inner_val, 'gap') else 'false') if _has_key(inner_val, 'gap') else 'false'
        ls = str(_get(inner_val, 'style')) if _has_key(inner_val, 'style') else 'None'
        lines.append(f'{indent}\t<dcscor:value xsi:type="v8ui:Line" width="{lw}" gap="{lg}">')
        lines.append(f'{indent}\t\t<v8ui:style xsi:type="v8ui:SpreadsheetDocumentCellLineType">{esc_xml_text(ls)}</v8ui:style>')
        lines.append(f'{indent}\t</dcscor:value>')
    elif is_font_dict:
        attr_parts = []
        for attr_name in ('ref', 'faceName', 'height', 'bold', 'italic', 'underline', 'strikeout', 'kind', 'scale'):
            if attr_name in inner_val:
                av = inner_val[attr_name]
                if av is not None:
                    attr_parts.append(f'{attr_name}="{esc_xml(str(av))}"')
        lines.append(f'{indent}\t<dcscor:value xsi:type="v8ui:Font" {" ".join(attr_parts)}/>')
    elif is_dict and _has_key(inner_val, 'field'):
        # Ссылка на поле (dcscor:Field) — значение параметра оформления = поле компоновки
        lines.append(f'{indent}\t<dcscor:value xsi:type="dcscor:Field">{esc_xml_text(str(_get(inner_val, "field")))}</dcscor:value>')
    elif is_dict:
        # Локализуемый текст параметра оформления: платформа объявляет xsi:type на dcscor:value
        emit_mltext(lines, f'{indent}\t', 'dcscor:value', inner_val, xsi_type='v8:LocalStringType')
    else:
        actual_val = (str(inner_val).lower() if isinstance(inner_val, bool) else str(inner_val)) if inner_val is not None else ''
        key_type_map = {
            'Размещение': 'dcscor:DataCompositionTextPlacementType',
            'ГоризонтальноеПоложение': 'v8ui:HorizontalAlign',
            'ВертикальноеПоложение': 'v8ui:VerticalAlign',
            'ОриентацияТекста': 'xs:decimal',
            'РасположениеИтогов': 'dcscor:DataCompositionTotalPlacement',
            'ТипМакета': 'dcsset:DataCompositionGroupTemplateType',
        }
        key_type = key_type_map.get(key)
        if key_type:
            lines.append(f'{indent}\t<dcscor:value xsi:type="{key_type}">{esc_xml_text(actual_val)}</dcscor:value>')
        elif re.match(r'^(style|web|win):', actual_val):
            lines.append(f'{indent}\t<dcscor:value xsi:type="v8ui:Color">{esc_xml_text(actual_val)}</dcscor:value>')
        elif actual_val == 'true' or actual_val == 'false':
            lines.append(f'{indent}\t<dcscor:value xsi:type="xs:boolean">{actual_val}</dcscor:value>')
        elif key == 'Текст' or key == 'Заголовок' or key == 'Формат':
            # Голая строка = плоский xs:string (нелокализованный литерал). Локализуемый → объект {ru,en}.
            # Пустая строка → самозакрывающийся тег (как у платформы).
            if actual_val == '':
                lines.append(f'{indent}\t<dcscor:value xsi:type="xs:string"/>')
            else:
                lines.append(f'{indent}\t<dcscor:value xsi:type="xs:string">{esc_xml_text(actual_val)}</dcscor:value>')
        elif re.match(r'^-?\d+(\.\d+)?$', actual_val):
            lines.append(f'{indent}\t<dcscor:value xsi:type="xs:decimal">{actual_val}</dcscor:value>')
        elif key == 'ЦветТекста' or key == 'ЦветФона' or key == 'ЦветГраницы':
            lines.append(f'{indent}\t<dcscor:value xsi:type="v8ui:Color">{esc_xml_text(actual_val)}</dcscor:value>')
        else:
            lines.append(f'{indent}\t<dcscor:value xsi:type="xs:string">{esc_xml_text(actual_val)}</dcscor:value>')
    if nested_items:
        if isinstance(nested_items, dict):
            for nk, nv in nested_items.items():
                emit_appearance_value(lines, nk, nv, f'{indent}\t')
    lines.append(f'{indent}</dcscor:item>')


# === Группировка строк динамического списка (DCS-структура ListSettings) ===
# Линейная цепочка <dcsset:item StructureItemGroup> (каждый уровень = одно поле в groupItems;
# вложенность — через дочерний <dcsset:item>). Плоская модель уровней (список всегда линеен).


def get_list_grouping_value(s):
    for k in ('grouping', 'structure', 'группировка'):
        if s.get(k):
            return s[k]
    return None


def parse_list_grouping(grouping):
    # Шорткат "A > B > C" → массив имён; массив строк/объектов → как есть.
    if not grouping:
        return []
    if isinstance(grouping, str):
        return [p.strip() for p in re.split(r'\s*>\s*', grouping) if p.strip()]
    return list(grouping)


def emit_group_item_field(lines, level, indent):
    if isinstance(level, str):
        field, gt, pat = level, 'Items', 'None'
        pab = pae = '0001-01-01T00:00:00'
    else:
        field = str(level.get('field', ''))
        gt = str(level.get('groupType') or 'Items')
        pat = str(level.get('periodAdditionType') or 'None')
        pab = str(level.get('periodAdditionBegin') or '0001-01-01T00:00:00')
        pae = str(level.get('periodAdditionEnd') or '0001-01-01T00:00:00')
    lines.append(f'{indent}<dcsset:item xsi:type="dcsset:GroupItemField">')
    lines.append(f'{indent}\t<dcsset:field>{esc_xml_text(field)}</dcsset:field>')
    lines.append(f'{indent}\t<dcsset:groupType>{esc_xml_text(gt)}</dcsset:groupType>')
    lines.append(f'{indent}\t<dcsset:periodAdditionType>{esc_xml_text(pat)}</dcsset:periodAdditionType>')
    # Авто-детект: ISO-дата → xs:dateTime, иначе путь → dcscor:Field.
    pab_t = 'xs:dateTime' if re.match(r'^\d{4}-\d{2}-\d{2}T', pab) else 'dcscor:Field'
    pae_t = 'xs:dateTime' if re.match(r'^\d{4}-\d{2}-\d{2}T', pae) else 'dcscor:Field'
    lines.append(f'{indent}\t<dcsset:periodAdditionBegin xsi:type="{pab_t}">{esc_xml_text(pab)}</dcsset:periodAdditionBegin>')
    lines.append(f'{indent}\t<dcsset:periodAdditionEnd xsi:type="{pae_t}">{esc_xml_text(pae)}</dcsset:periodAdditionEnd>')
    lines.append(f'{indent}</dcsset:item>')


def emit_list_grouping_levels(lines, levels, i, indent):
    lines.append(f'{indent}<dcsset:item xsi:type="dcsset:StructureItemGroup">')
    lines.append(f'{indent}\t<dcsset:groupItems>')
    emit_group_item_field(lines, levels[i], f'{indent}\t\t')
    lines.append(f'{indent}\t</dcsset:groupItems>')
    if i < len(levels) - 1:
        emit_list_grouping_levels(lines, levels, i + 1, f'{indent}\t')
    lines.append(f'{indent}</dcsset:item>')


def emit_list_grouping(lines, grouping, indent):
    levels = parse_list_grouping(grouping)
    if not levels:
        return
    emit_list_grouping_levels(lines, levels, 0, indent)


# === Вычисляемые поля DataSet динамического списка (<CalculatedField>) ===
# Зеркало skd calculatedFields: shorthand "Имя [Заголовок]: тип = Выражение #noField #noFilter
# #noGroup #noOrder" или объект. Форм-специфика: dcssch:-теги + presentationExpression/orderExpression.


def parse_calc_shorthand(s):
    restrict = re.findall(r'#(noField|noFilter|noCondition|noGroup|noOrder)\b', s)
    s = re.sub(r'\s*#(?:noField|noFilter|noCondition|noGroup|noOrder)\b', '', s)
    eq = s.find('=')
    lhs, rhs = (s[:eq], s[eq + 1:].strip()) if eq > 0 else (s, '')
    title = ''
    m = re.search(r'\[([^\]]+)\]', lhs)
    if m:
        title = m.group(1)
        lhs = re.sub(r'\s*\[[^\]]+\]', '', lhs)
    lhs = lhs.strip()
    typ, data_path = '', lhs
    if ':' in lhs:
        data_path, t = lhs.split(':', 1)
        data_path, typ = data_path.strip(), resolve_type_str(t.strip())
    return {'dataPath': data_path, 'expression': rhs, 'type': typ, 'title': title, 'restrict': restrict}


def emit_calc_fields(lines, calc_fields, indent):
    if not calc_fields:
        return
    for cf in calc_fields:
        if isinstance(cf, str):
            p = parse_calc_shorthand(cf)
            data_path, expression, title = p['dataPath'], p['expression'], p['title']
            type_str = p['type']
            restrict = [_CALC_RESTRICT_MAP[r] for r in p['restrict'] if r in _CALC_RESTRICT_MAP]
            pres_expr = order_expr = None
        else:
            data_path = str(cf.get('dataPath') or cf.get('field') or cf.get('name', ''))
            expression = str(cf.get('expression', ''))
            title = cf.get('title')
            type_str = cf.get('valueType') or cf.get('type')
            type_str = str(type_str) if type_str else None
            ur = cf.get('useRestriction') or cf.get('restrict')
            if isinstance(ur, dict):
                restrict = [k for k in ('field', 'condition', 'group', 'order') if to_dsl_bool(ur.get(k), k, False)]
            elif isinstance(ur, str):
                restrict = [_CALC_RESTRICT_MAP.get(t.strip().lstrip('#'), t.strip().lstrip('#')) for t in ur.split() if t.strip()]
            elif isinstance(ur, list):
                restrict = [_CALC_RESTRICT_MAP.get(str(r), str(r)) for r in ur]
            else:
                restrict = []
            pres_expr = cf.get('presentationExpression')
            order_expr = cf.get('orderExpression')
        ci = f'{indent}\t'
        lines.append(f'{indent}<CalculatedField>')
        lines.append(f'{ci}<dcssch:dataPath>{esc_xml_text(data_path)}</dcssch:dataPath>')
        lines.append(f'{ci}<dcssch:expression>{esc_xml_text(expression)}</dcssch:expression>')
        if title:
            emit_mltext(lines, ci, 'dcssch:title', title, xsi_type='v8:LocalStringType')
        if restrict:
            lines.append(f'{ci}<dcssch:useRestriction>')
            for r in ('field', 'condition', 'group', 'order'):
                if r in restrict:
                    lines.append(f'{ci}\t<dcssch:{r}>true</dcssch:{r}>')
            lines.append(f'{ci}</dcssch:useRestriction>')
        if pres_expr:
            lines.append(f'{ci}<dcssch:presentationExpression>{esc_xml_text(str(pres_expr))}</dcssch:presentationExpression>')
        if order_expr:
            for oe in (order_expr if isinstance(order_expr, list) else [order_expr]):
                if isinstance(oe, str):
                    expr_v, otype, auto = oe, 'Asc', 'false'
                else:
                    expr_v = str(oe.get('expression', ''))
                    otype = str(oe.get('orderType', 'Asc'))
                    auto = 'true' if oe.get('autoOrder') else 'false'
                lines.append(f'{ci}<dcssch:orderExpression>')
                lines.append(f'{ci}\t<expression xmlns="{_DCS_COMMON_NS}">{esc_xml_text(expr_v)}</expression>')
                lines.append(f'{ci}\t<orderType xmlns="{_DCS_COMMON_NS}">{otype}</orderType>')
                lines.append(f'{ci}\t<autoOrder xmlns="{_DCS_COMMON_NS}">{auto}</autoOrder>')
                lines.append(f'{ci}</dcssch:orderExpression>')
        if type_str:
            emit_dl_value_type(lines, type_str, ci)
        lines.append(f'{indent}</CalculatedField>')


# Ограничения использования поля/вычисляемого поля (useRestriction / attributeUseRestriction).
# Значение: объект {field?,condition?,group?,order?} | флаг-строка "#noField …" | массив.


def parse_restrict(ur):
    if not ur:
        return []
    if isinstance(ur, dict):
        return [k for k in ('field', 'condition', 'group', 'order') if to_dsl_bool(ur.get(k), k, False)]
    if isinstance(ur, str):
        return [_CALC_RESTRICT_MAP.get(t.strip().lstrip('#'), t.strip().lstrip('#')) for t in ur.split() if t.strip()]
    if isinstance(ur, list):
        return [_CALC_RESTRICT_MAP.get(str(r), str(r)) for r in ur]
    return []


def emit_restrict_block(lines, tag, ur, indent):
    r = parse_restrict(ur)
    if not r:
        return
    lines.append(f'{indent}<dcssch:{tag}>')
    for k in ('field', 'condition', 'group', 'order'):
        if k in r:
            lines.append(f'{indent}\t<dcssch:{k}>true</dcssch:{k}>')
    lines.append(f'{indent}</dcssch:{tag}>')


def emit_conditional_appearance(lines, items, indent, block_view_mode=None, block_user_setting_id=None, wrap_tag='dcsset:conditionalAppearance', block_user_setting_presentation=None):
    has_items = bool(items) and len(items) > 0
    has_block_meta = (block_view_mode is not None) or (block_user_setting_id is not None) or (block_user_setting_presentation is not None)
    if not has_items and not has_block_meta:
        return
    lines.append(f'{indent}<{wrap_tag}>')
    for ca in (items or []):
        lines.append(f'{indent}\t<dcsset:item>')
        if (not get_dsl_bool(ca, ['use'], True)):
            lines.append(f'{indent}\t\t<dcsset:use>false</dcsset:use>')
        if ca.get('selection') and len(ca['selection']) > 0:
            lines.append(f'{indent}\t\t<dcsset:selection>')
            for sel in ca['selection']:
                lines.append(f'{indent}\t\t\t<dcsset:item>')
                lines.append(f'{indent}\t\t\t\t<dcsset:field>{esc_xml_text(str(sel))}</dcsset:field>')
                lines.append(f'{indent}\t\t\t</dcsset:item>')
            lines.append(f'{indent}\t\t</dcsset:selection>')
        else:
            lines.append(f'{indent}\t\t<dcsset:selection/>')
        if ca.get('filter') and len(ca['filter']) > 0:
            emit_filter(lines, ca['filter'], f'{indent}\t\t')
        else:
            lines.append(f'{indent}\t\t<dcsset:filter/>')
        if ca.get('appearance'):
            lines.append(f'{indent}\t\t<dcsset:appearance>')
            for k, v in ca['appearance'].items():
                emit_appearance_value(lines, k, v, f'{indent}\t\t\t')
            lines.append(f'{indent}\t\t</dcsset:appearance>')
        if ca.get('presentation'):
            if isinstance(ca['presentation'], dict):
                # Мультиязык → LocalStringType (платформа объявляет тип у локализованного presentation)
                lines.append(f'{indent}\t\t<dcsset:presentation xsi:type="v8:LocalStringType">')
                emit_ml_items(lines, f'{indent}\t\t\t', ca['presentation'])
                lines.append(f'{indent}\t\t</dcsset:presentation>')
            else:
                lines.append(f'{indent}\t\t<dcsset:presentation xsi:type="xs:string">{esc_xml_text(str(ca["presentation"]))}</dcsset:presentation>')
        if ca.get('viewMode'):
            lines.append(f'{indent}\t\t<dcsset:viewMode>{esc_xml_text(str(ca["viewMode"]))}</dcsset:viewMode>')
        if ca.get('userSettingID'):
            uid = new_uuid() if str(ca['userSettingID']) == 'auto' else str(ca['userSettingID'])
            lines.append(f'{indent}\t\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
        if ca.get('userSettingPresentation'):
            emit_us_presentation(lines, f'{indent}\t\t', 'dcsset:userSettingPresentation', ca['userSettingPresentation'])
        if ca.get('useInDontUse') and len(ca['useInDontUse']) > 0:
            use_in_order = ['group', 'hierarchicalGroup', 'overall', 'fieldsHeader', 'header',
                            'parameters', 'filter', 'resourceFieldsHeader', 'overallHeader',
                            'overallResourceFieldsHeader']
            sset = {str(n): True for n in ca['useInDontUse']}
            for n in use_in_order:
                if n in sset:
                    tag = 'useIn' + n[0].upper() + n[1:]
                    lines.append(f'{indent}\t\t<dcsset:{tag}>DontUse</dcsset:{tag}>')
        lines.append(f'{indent}\t</dcsset:item>')
    if block_view_mode is not None:
        lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(block_view_mode))}</dcsset:viewMode>')
    if block_user_setting_id is not None:
        uid = new_uuid() if str(block_user_setting_id) == 'auto' else str(block_user_setting_id)
        lines.append(f'{indent}\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
    if block_user_setting_presentation is not None:
        emit_us_presentation(lines, f'{indent}\t', 'dcsset:userSettingPresentation', block_user_setting_presentation)
    lines.append(f'{indent}</{wrap_tag}>')


def _ensure_unique(name, seen, kind):
    if name.lower() in seen:
        print(f"[ERROR] Duplicate {kind} name '{name}' — names must be unique within their collection in a 1C form (set a unique 'name')", file=sys.stderr)
        sys.exit(1)
    seen.add(name.lower())


# --- Event handler name generator ---


def normalize_panel_synonyms(el):
    if not isinstance(el, dict):
        return
    for canon, syns in PANEL_SYNONYMS.items():
        for syn in syns:
            if syn in el and isinstance(el[syn], (list, dict)):
                if syn != canon and canon not in el:
                    el[canon] = el.pop(syn)
                break


# Maps Russian/English root of typed reference path to canonical English root


def normalize_meta_type_ref(ref):
    # "Справочник.Контрагенты" → "Catalog.Контрагенты"; уже англ — без изменений
    if not ref:
        return ref
    dot = ref.find('.')
    if dot < 1:
        return ref
    root = ref[:dot]
    if root in REF_ROOT_SYNONYMS:
        return REF_ROOT_SYNONYMS[root] + ref[dot:]
    return ref


def normalize_choice_value(value):
    """Returns dict {xsi_type, text} for a choiceList item value."""
    if isinstance(value, bool):
        return {"xsi_type": "xs:boolean", "text": "true" if value else "false"}
    if isinstance(value, (int, float)):
        return {"xsi_type": "xs:decimal", "text": str(value)}

    s = "" if value is None else str(value)
    if not s:
        return {"xsi_type": "xs:string", "text": ""}

    # ISO datetime ("2020-01-01T00:00:00") → xs:dateTime
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}', s):
        return {"xsi_type": "xs:dateTime", "text": s}

    # Raw-ссылка по GUID (метаданные.значение) "GUID.GUID" → xr:DesignTimeRef (всегда ссылка, не строка)
    if re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\.[0-9a-fA-F]{8}-[0-9a-fA-F-]+', s):
        return {"xsi_type": "xr:DesignTimeRef", "text": s}

    parts = s.split(".")
    if len(parts) >= 2:
        root = parts[0]
        canon_root = None
        if root in REF_ROOT_SYNONYMS:
            canon_root = REF_ROOT_SYNONYMS[root]
        elif root in REF_ROOT_SYNONYMS.values():
            canon_root = root

        if canon_root:
            type_name = parts[1]
            normalized = None
            if canon_root == "Enum":
                if len(parts) == 3 and parts[2] == 'EmptyRef':
                    # "Enum.X.EmptyRef" — пустая ссылка, НЕ значение перечисления (без .EnumValue.)
                    normalized = f"Enum.{type_name}.EmptyRef"
                elif len(parts) == 3:
                    normalized = f"Enum.{type_name}.EnumValue.{parts[2]}"
                elif len(parts) >= 4:
                    member = parts[2]
                    if member in ENUM_VALUE_SYNONYMS:
                        rest = ".".join(parts[3:])
                    else:
                        rest = ".".join(parts[2:])
                    normalized = f"Enum.{type_name}.EnumValue.{rest}"
            else:
                if len(parts) >= 3:
                    tail = ".".join(parts[1:])
                    normalized = f"{canon_root}.{tail}"

            if normalized:
                return {"xsi_type": "xr:DesignTimeRef", "text": normalized}

    return {"xsi_type": "xs:string", "text": s}


def emit_choice_presentation(lines, pres, indent):
    """Accepts None/empty → <Presentation/>; str → ru only; dict → multi-lang."""
    if pres is None or (isinstance(pres, str) and pres == ""):
        lines.append(f"{indent}<Presentation/>")
        return

    if isinstance(pres, str):
        pairs = [("ru", pres)]
    elif isinstance(pres, dict):
        pairs = [(str(k), str(v)) for k, v in pres.items()]
    else:
        pairs = [("ru", str(pres))]

    lines.append(f"{indent}<Presentation>")
    for lang, content in pairs:
        lines.append(f"{indent}\t<v8:item>")
        lines.append(f"{indent}\t\t<v8:lang>{lang}</v8:lang>")
        lines.append(f"{indent}\t\t<v8:content>{esc_xml_text(content)}</v8:content>")
        lines.append(f"{indent}\t</v8:item>")
    lines.append(f"{indent}</Presentation>")


def choice_value_tag(norm):
    # <Value> для choiceList/choiceParameters: пустой текст → самозакрывающийся тег (зеркало платформы).
    if not norm["text"]:
        return f'<Value xsi:type="{norm["xsi_type"]}"/>'
    return f'<Value xsi:type="{norm["xsi_type"]}">{esc_xml_text(norm["text"])}</Value>'


def emit_choice_list(lines, el, indent):
    # <ChoiceList> — у RadioButtonField и InputField. Элемент: { value, presentation?/title? }.
    choice_list = el.get('choiceList') or []
    if not choice_list:
        return
    lines.append(f'{indent}<ChoiceList>')
    item_indent = f'{indent}\t'
    for item in choice_list:
        if not isinstance(item, dict):
            continue
        val_raw = item.get('value', item.get('значение'))
        has_pres = any(k in item for k in ('presentation', 'представление', 'title'))
        pres_raw = item.get('presentation', item.get('представление', item.get('title')))

        # valueType: явный xsi:type значения (системное перечисление ent:*, иной не-примитив) —
        # переопределяет авто-детект (normalize_choice_value вывела бы xs:string).
        vt_raw = item.get('valueType')
        if vt_raw == 'nil':
            norm = {'xsi_type': None, 'text': None, 'nil': True}
        elif vt_raw:
            norm = {'xsi_type': str(vt_raw), 'text': '' if val_raw is None else str(val_raw)}
        else:
            norm = normalize_choice_value(val_raw)

        if not has_pres:
            if norm.get('xsi_type') == 'xr:DesignTimeRef':
                tail = norm['text'].split('.')[-1]
                pres_raw = title_from_name(tail)
            else:
                pres_raw = norm.get('text')

        lines.append(f'{item_indent}<xr:Item>')
        val_indent = f'{item_indent}\t'
        lines.append(f'{val_indent}<xr:Presentation/>')
        lines.append(f'{val_indent}<xr:CheckState>0</xr:CheckState>')
        lines.append(f'{val_indent}<xr:Value xsi:type="FormChoiceListDesTimeValue">')
        emit_choice_presentation(lines, pres_raw, f'{val_indent}\t')
        val_tag = '<Value xsi:nil="true"/>' if norm.get('nil') else choice_value_tag(norm)
        lines.append(f'{val_indent}\t{val_tag}')
        lines.append(f'{val_indent}</xr:Value>')
        lines.append(f'{item_indent}</xr:Item>')
    lines.append(f'{indent}</ChoiceList>')


def get_el_prop(obj, names):
    # Читает свойство из dict по списку синонимов (первый найденный, иначе None).
    if not isinstance(obj, dict):
        return None
    for n in names:
        if n in obj:
            return obj[n]
    return None


def to_scalar_literal(s):
    # Литерал shorthand → тип: true/false → bool, целое/дробное → число, иначе строка.
    t = str(s).strip()
    if t.lower() == 'true':
        return True
    if t.lower() == 'false':
        return False
    if re.fullmatch(r'-?\d+', t):
        return int(t)
    if re.fullmatch(r'-?\d+\.\d+', t):
        return float(t)
    return t


def from_choice_param_shorthand(s):
    # "name=value" либо "name=v1, v2, …" (запятые → массив). → {name, value}.
    eq = s.find('=')
    if eq < 0:
        return {'name': s.strip()}
    name = s[:eq].strip()
    rest = s[eq + 1:]
    if ',' in rest:
        return {'name': name, 'value': [to_scalar_literal(p) for p in rest.split(',')]}
    return {'name': name, 'value': to_scalar_literal(rest)}


def from_choice_param_link_shorthand(s):
    # "name=dataPath" либо "name=dataPath:DontChange". → {name, dataPath, valueChange?}.
    eq = s.find('=')
    if eq < 0:
        return {'name': s.strip()}
    o = {'name': s[:eq].strip()}
    rest = s[eq + 1:].strip()
    m = re.fullmatch(r'(.*):(Clear|DontChange|очистить|неизменять)', rest, re.IGNORECASE)
    if m:
        o['dataPath'] = m.group(1).strip()
        o['valueChange'] = m.group(2)
    else:
        o['dataPath'] = rest
    return o


def from_type_link_shorthand(s):
    # "dataPath" либо "dataPath#linkItem". → {dataPath, linkItem}.
    m = re.fullmatch(r'(.*)#(\d+)', str(s))
    if m:
        return {'dataPath': m.group(1).strip(), 'linkItem': int(m.group(2))}
    return {'dataPath': str(s).strip()}


def emit_choice_param_value(lines, value, indent):
    # Внутреннее значение параметра выбора (FormChoiceListDesTimeValue): <Presentation/> + <Value>.
    # Скаляр → один Value; массив → v8:FixedArray из вложенных FormChoiceListDesTimeValue.
    lines.append(f'{indent}<Presentation/>')
    if isinstance(value, (list, tuple)):
        lines.append(f'{indent}<Value xsi:type="v8:FixedArray">')
        for v in value:
            norm = normalize_choice_value(v)
            lines.append(f'{indent}\t<v8:Value xsi:type="FormChoiceListDesTimeValue">')
            lines.append(f'{indent}\t\t<Presentation/>')
            lines.append(f'{indent}\t\t{choice_value_tag(norm)}')
            lines.append(f'{indent}\t</v8:Value>')
        lines.append(f'{indent}</Value>')
    else:
        norm = normalize_choice_value(value)
        lines.append(f'{indent}{choice_value_tag(norm)}')


def emit_choice_parameters(lines, el, indent):
    # <ChoiceParameters> (параметры выбора поля ввода) — [{name, value}]. value через
    # normalize_choice_value; массив значений → FixedArray. Рус. синонимы имя/значение.
    cp = el.get('choiceParameters') or []
    if not cp:
        return
    lines.append(f'{indent}<ChoiceParameters>')
    for item in cp:
        if isinstance(item, str):
            item = from_choice_param_shorthand(item)
        name = get_el_prop(item, ('name', 'имя'))
        has_val = isinstance(item, dict) and ('value' in item or 'значение' in item)
        val = get_el_prop(item, ('value', 'значение'))
        name_s = '' if name is None else str(name)
        lines.append(f'{indent}\t<app:item name="{esc_xml(name_s)}">')
        # Параметр выбора без значения → <app:value xsi:nil="true"/> (платформа, 13 в корпусе);
        # со значением (в т.ч. пустой строкой) → FormChoiceListDesTimeValue.
        if not has_val:
            lines.append(f'{indent}\t\t<app:value xsi:nil="true"/>')
        else:
            lines.append(f'{indent}\t\t<app:value xsi:type="FormChoiceListDesTimeValue">')
            emit_choice_param_value(lines, val, f'{indent}\t\t\t')
            lines.append(f'{indent}\t\t</app:value>')
        lines.append(f'{indent}\t</app:item>')
    lines.append(f'{indent}</ChoiceParameters>')


def emit_choice_parameter_links(lines, el, indent):
    # <ChoiceParameterLinks> (связи параметров выбора) — [{name, dataPath, valueChange?}].
    # valueChange всегда эмитится, дефолт Clear; forgiving Clear/DontChange + рус. синонимы.
    cpl = el.get('choiceParameterLinks') or []
    if not cpl:
        return
    lines.append(f'{indent}<ChoiceParameterLinks>')
    for lk in cpl:
        if isinstance(lk, str):
            lk = from_choice_param_link_shorthand(lk)
        name = get_el_prop(lk, ('name', 'имя'))
        dp = get_el_prop(lk, ('dataPath', 'path', 'путь'))
        vc_raw = get_el_prop(lk, ('valueChange', 'режимИзменения'))
        vc = 'Clear'
        if vc_raw:
            s = str(vc_raw).lower()
            if s in ('clear', 'очистить', 'очистка'):
                vc = 'Clear'
            elif s in ('dontchange', 'неизменять', 'неменять', 'нет'):
                vc = 'DontChange'
            else:
                vc = str(vc_raw)
        name_s = '' if name is None else str(name)
        dp_s = '' if dp is None else str(dp)
        lines.append(f'{indent}\t<xr:Link>')
        lines.append(f'{indent}\t\t<xr:Name>{esc_xml_text(name_s)}</xr:Name>')
        lines.append(f'{indent}\t\t<xr:DataPath xsi:type="xs:string">{esc_xml_text(dp_s)}</xr:DataPath>')
        lines.append(f'{indent}\t\t<xr:ValueChange>{vc}</xr:ValueChange>')
        lines.append(f'{indent}\t</xr:Link>')
    lines.append(f'{indent}</ChoiceParameterLinks>')


def emit_type_link(lines, el, indent):
    # <TypeLink> (связь по типу) — {dataPath, linkItem}. linkItem дефолт 0.
    tl = el.get('typeLink')
    if not tl:
        return
    if isinstance(tl, str):
        tl = from_type_link_shorthand(tl)
    dp = get_el_prop(tl, ('dataPath', 'path', 'путь'))
    li = get_el_prop(tl, ('linkItem', 'элементСвязи'))
    if li is None:
        li = 0
    dp_s = '' if dp is None else str(dp)
    lines.append(f'{indent}<TypeLink>')
    lines.append(f'{indent}\t<xr:DataPath>{esc_xml_text(dp_s)}</xr:DataPath>')
    lines.append(f'{indent}\t<xr:LinkItem>{li}</xr:LinkItem>')
    lines.append(f'{indent}</TypeLink>')


def normalize_radio_button_type(raw):
    if not raw:
        return "Auto"
    s = str(raw).strip().lower()
    if s in ("auto", "авто"):
        return "Auto"
    if s in ("radiobutton", "radiobuttons", "переключатель", "радио"):
        return "RadioButtons"
    if s in ("tumbler", "тумблер"):
        return "Tumbler"
    return str(raw).strip()


def get_handler_name(element_name, event_name, xml_tag='', call_type=''):
    entry = get_event_entry(xml_tag, event_name)
    name = f"{element_name}{entry[0]}" if entry and entry[0] else f"{element_name}{event_name}"
    # Обработчик с видом вызова (расширение) — как называет Конфигуратор: префикс расширения + имя + вид вызова.
    # Без этого имя совпало бы с процедурой исходной формы.
    if call_type:
        name = f"{_ext_name_prefix}{name}" + {'Before': '\u041f\u0435\u0440\u0435\u0434', 'After': '\u041f\u043e\u0441\u043b\u0435', 'Override': '\u0412\u043c\u0435\u0441\u0442\u043e'}.get(call_type, '')
    return name


def get_element_name(el, type_key):
    if el.get('name'):
        return str(el['name'])
    return str(el.get(type_key, ''))


# Имя события из DSL. События платформы пишутся с заглавной (OnOpen); строчная первая буква — либо
# событие в другом регистре (приводится к каталогу), либо ключ не на своём месте (remove, handler…) — ошибка.
def resolve_event_name(xml_tag, name, ctx):
    name = '' if name is None else str(name)
    if not name:
        print(f"[ERROR] {ctx}: event name is empty — a list item object needs \"event\": "
              f"{{ \"event\": \"OnChange\", \"handler\": \"Name\" }}", file=sys.stderr)
        sys.exit(1)
    if xml_tag and xml_tag in EVENT_CATALOG:
        for k in EVENT_CATALOG[xml_tag]:
            if k.lower() == name.lower():
                return k
    if name[:1].isascii() and name[:1].isupper():
        return name
    hint = ('to unbind a handler in form-edit, set the event to null: { "OnOpen": null }' if name in ('remove', 'delete')
            else 'keys of events are event names (OnOpen), values are handler names')
    print(f"[ERROR] {ctx}: '{name}' is not an event name — {hint}", file=sys.stderr)
    sys.exit(1)


# Собрать упорядоченный список событий элемента (имя, обработчик) из DSL.
# Объект { Событие: ИмяОбработчика | { handler, callType } | [ … ] } — имена явно;
# список [ "Событие" | { event, handler?, callType? } ] — имена по конвенции (get_handler_name).
# null в объекте здесь — ошибка: снимать у нового элемента нечего (снятие — в form-edit, до этой функции).
# Legacy (принимается ради совместимости): el['on'] (как список) + el['handlers'] (переопределение имён).
def get_event_pairs(el, element_name, xml_tag=''):
    pairs = []
    ctx = 'Form events' if xml_tag == 'Form' else f"Element '{element_name}' events"
    events = el.get('events')
    lst = None
    if isinstance(events, list):
        lst = events
    elif events:
        if not isinstance(events, dict):
            print(f"[ERROR] {ctx}: events — an object {{ \"OnChange\": \"Handler\" }} or a list of events [\"OnChange\"]", file=sys.stderr)
            sys.exit(1)
        for ev_key, val in events.items():
            ev_name = resolve_event_name(xml_tag, ev_key, ctx)
            # Значение — имя обработчика; объект { handler, callType } или массив таких объектов
            # (в расширении на одно событие вешают и Before, и After)
            if val == []:
                print(f"[ERROR] {ctx}: '{ev_name}' — empty list, specify the handler name", file=sys.stderr)
                sys.exit(1)
            for v in (val if isinstance(val, list) else [val]):
                if isinstance(v, dict):
                    handler = '' if v.get('handler') is None else str(v.get('handler'))
                    call_type = normalize_call_type(v.get('callType'), element_name, ev_name)
                else:
                    handler = '' if v is None else str(v)
                    call_type = ''
                if not handler:
                    print(f"[ERROR] {ctx}: '{ev_name}' has no handler name — null unbinds a handler only when editing a form (form-edit); "
                          f"for a handler named by convention list the event: \"events\": [\"{ev_name}\"]", file=sys.stderr)
                    sys.exit(1)
                pairs.append((ev_name, handler, call_type))
    elif el.get('on'):
        lst = el['on'] if isinstance(el['on'], list) else [el['on']]
    if lst is not None:
        handlers = el.get('handlers') or {}
        for evt in lst:
            if isinstance(evt, dict):
                evt_name = resolve_event_name(xml_tag, evt.get('event', ''), ctx)
                handler = '' if evt.get('handler') is None else str(evt.get('handler'))
                call_type = normalize_call_type(evt.get('callType'), element_name, evt_name)
            else:
                evt_name, handler, call_type = resolve_event_name(xml_tag, evt, ctx), '', ''
            if not handler:
                hk = next((k for k in handlers if str(k).lower() == evt_name.lower() and handlers[k]), None)
                handler = str(handlers[hk]) if hk is not None else get_handler_name(element_name, evt_name, xml_tag, call_type)
            pairs.append((evt_name, handler, call_type))
    return pairs


# Пары событий в порядке, в котором их пишет платформа (get_event_rank); равные — в порядке ввода.
# Только для вывода <Events>: заготовки в модуле идут в порядке ввода.
def sort_event_pairs(pairs, xml_tag):
    return sorted(pairs, key=lambda p: get_event_rank(xml_tag, p[0], p[2]))


# Вид вызова обработчика в расширении: Before / After / Override (регистр не важен); пусто — не указан.


def normalize_call_type(raw, element_name, event_name):
    if raw is None or str(raw) == '':
        return ''
    for v in ('Before', 'After', 'Override'):
        if str(raw).lower() == v.lower():
            return v
    print(f"[ERROR] Element '{element_name}', event '{event_name}': callType '{raw}' — expected Before, After or Override", file=sys.stderr)
    sys.exit(1)


# Проверить, подключено ли событие к элементу (в любом из форматов).


def emit_events(lines, el, element_name, indent, xml_tag, source=''):
    pairs = get_event_pairs(el, element_name, xml_tag)
    if not pairs:
        return
    test_event_pairs(pairs, xml_tag, element_name, source)
    table = element_name if xml_tag == 'Table' else _handler_table['name']
    for ev_name, handler, _ in pairs:
        register_handler(handler, 'element', xml_tag, ev_name, table)

    lines.append(f"{indent}<Events>")
    for ev_name, handler, call_type in sort_event_pairs(pairs, xml_tag):
        ct_attr = f' callType="{call_type}"' if call_type else ''
        lines.append(f'{indent}\t<Event name="{ev_name}"{ct_attr}>{handler}</Event>')
    lines.append(f"{indent}</Events>")


# Детектор «настоящей» inline-разметки (1С: <link>/<b>/<color>/… и </>). Должен быть
# идентичен form-decompile/form-compile.ps1, иначе гибрид-раундтрип поедет.


def _has_real_markup(text):
    if text is None:
        return False
    vals = list(text.values()) if isinstance(text, dict) else [text]
    return any(_FMT_MARKUP_RE.search(str(v)) for v in vals)


def resolve_ml_formatted(val):
    # {text, formatted} = явный override; строка/мапа → авто-детект formatted
    if isinstance(val, dict) and 'text' in val:
        return val['text'], to_dsl_bool(val.get('formatted'), 'formatted', False)
    return val, _has_real_markup(val)


# ExtendedTooltip — это LabelDecoration: own-content (layout/оформление/флаги/hyperlink) ±текст.
# Признак структурированной формы: объект с любым НЕ-текстовым ключом ({text,formatted}/{ru,en} → текст).


def emit_companion_title(lines, content, indent):
    text, fmt = resolve_ml_formatted(content)
    lines.append(f'{indent}<Title formatted="{"true" if fmt else "false"}">')
    emit_ml_items(lines, f'{indent}\t', text)
    lines.append(f'{indent}</Title>')


def emit_companion(lines, tag, name, indent, content=None):
    cid = new_id()
    has_content = content is not None and not (isinstance(content, str) and content == '')
    if not has_content:
        lines.append(f'{indent}<{tag} name="{name}" id="{cid}"/>')
        return
    inner = f'{indent}\t'
    # DI-only объект ({ displayImportance }) — self-closing, как у платформы.
    if isinstance(content, dict) and len(content) == 1:
        k0 = next(iter(content))
        if isinstance(k0, str) and k0.lower() == 'displayimportance':
            lines.append(f'{indent}<{tag} name="{name}" id="{cid}"{di_attr(content)}/>')
            return
    # DI-Attr от собственного объекта компаньона (не от владельца) — зеркало ps1
    lines.append(f'{indent}<{tag} name="{name}" id="{cid}"{di_attr(content if isinstance(content, dict) else None)}>')
    is_obj = isinstance(content, dict)
    txt_present = is_obj and 'text' in content
    lang_map = {}
    fmt_present = False
    fmt_val = None
    if is_obj:
        lang_map = {k: v for k, v in content.items()
                    if isinstance(k, str) and _LANG_CODE_RE.match(k)}
        if 'formatted' in content:
            fmt_val = content.get('formatted')
        fmt_present = fmt_val is not None and str(fmt_val) != ''
    if is_obj and any(k in content for k in COMPANION_STRUCT_KEYS):
        # own-content ПЕРЕД Title (в корпусе layout-first 582 vs 10).
        emit_common_flags(lines, content, inner)
        if get_dsl_bool(content, ['hyperlink'], False):
            lines.append(f'{inner}<Hyperlink>true</Hyperlink>')
        emit_layout(lines, content, inner)
        emit_appearance(lines, content, inner, 'decoration')
        if txt_present:
            emit_companion_title(lines, content, inner)
        elif lang_map:
            if fmt_present:
                emit_companion_title(lines, {'text': lang_map, 'formatted': fmt_val}, inner)
            else:
                emit_companion_title(lines, lang_map, inner)
        # ToolTip компаньона (подсказка самой расширенной подсказки) — после Title (порядок схемы LabelDecoration)
        if content.get('tooltip'):
            emit_mltext(lines, inner, 'ToolTip', content['tooltip'])
        # События компаньона (ExtendedTooltip = LabelDecoration: напр. URLProcessing у hyperlink-подсказки)
        emit_events(lines, content, name, inner, 'ExtendedTooltip')
    else:
        if is_obj and not txt_present:
            if lang_map:
                if fmt_present:
                    emit_companion_title(lines, {'text': lang_map, 'formatted': fmt_val}, inner)
                else:
                    emit_companion_title(lines, lang_map, inner)
            elif not fmt_present:
                emit_companion_title(lines, content, inner)
        else:
            emit_companion_title(lines, content, inner)
    lines.append(f'{indent}</{tag}>')


def emit_companion_panel(lines, tag, name, indent, panel):
    # Companion-командная-панель (ContextMenu/AutoCommandBar) с контентом: { autofill?, horizontalAlign?, children?[] }
    # или массив = shorthand для { children }. Пусто/нет → self-closing.
    cid = new_id()
    autofill = None
    halign = None
    children = None
    if isinstance(panel, list):
        children = panel
    elif panel is not None:
        if panel.get('autofill') is not None:
            autofill = to_dsl_bool(panel.get('autofill'), 'autofill', False)
        if panel.get('horizontalAlign'):
            halign = str(panel.get('horizontalAlign'))
        children = panel.get('children')
    has_children = bool(children) and len(children) > 0
    # Платформа пишет <Autofill> только при false; true = дефолт (тег опускается).
    emit_af_false = (autofill is False)
    di = di_attr(panel)
    if not emit_af_false and not has_children and not halign:
        lines.append(f'{indent}<{tag} name="{name}" id="{cid}"{di}/>')
        return
    lines.append(f'{indent}<{tag} name="{name}" id="{cid}"{di}>')
    if halign:
        lines.append(f'{indent}\t<HorizontalAlign>{halign}</HorizontalAlign>')
    if emit_af_false:
        lines.append(f'{indent}\t<Autofill>false</Autofill>')
    if has_children:
        lines.append(f'{indent}\t<ChildItems>')
        for c in children:
            emit_element(lines, c, f'{indent}\t\t', in_cmd_bar=True)
        lines.append(f'{indent}\t</ChildItems>')
    lines.append(f'{indent}</{tag}>')


# Дополнения командной панели таблицы: тип DSL → XML-тег + AdditionSource.Type + суффикс имени.


def get_hlocation(el):
    # HorizontalLocation: auto (дефолт, опускаем) / left / right; forgiving + рус.
    if not isinstance(el, dict):
        return None
    v = el.get('horizontalLocation')
    if not v:
        return None
    s = str(v).lower()
    if s in ('auto', 'авто'):
        return None
    if s in ('left', 'слева', 'лево'):
        return 'Left'
    if s in ('right', 'справа', 'право'):
        return 'Right'
    if s in ('center', 'центр', 'по центру'):
        return 'Center'
    return str(v)


def emit_addition_body(lines, props, source, src_type, add_name, indent):
    # Тело дополнения: AdditionSource + свойства (как у поля) + companions. props может быть None.
    inner = f'{indent}\t'
    lines.append(f'{inner}<AdditionSource>')
    lines.append(f'{inner}\t<Item>{source}</Item>')
    lines.append(f'{inner}\t<Type>{src_type}</Type>')
    lines.append(f'{inner}</AdditionSource>')
    if props:
        if props.get('title'):
            emit_mltext(lines, inner, 'Title', props['title'])
        emit_common_flags(lines, props, inner)
        if props.get('tooltip'):
            emit_mltext(lines, inner, 'ToolTip', props['tooltip'])
        if props.get('tooltipRepresentation'):
            lines.append(f'{inner}<ToolTipRepresentation>{props["tooltipRepresentation"]}</ToolTipRepresentation>')
        hl = get_hlocation(props)
        if hl:
            lines.append(f'{inner}<HorizontalLocation>{hl}</HorizontalLocation>')
        emit_layout(lines, props, inner)
        emit_appearance(lines, props, inner, 'field')
    emit_companion(lines, 'ContextMenu', f'{add_name}КонтекстноеМеню', inner)
    emit_companion(lines, 'ExtendedTooltip', f'{add_name}РасширеннаяПодсказка', inner)


def emit_addition(lines, el, name, eid, type_key, indent):
    # Кастомное дополнение (тип-элемент в commandBar): source дефолтит в текущую таблицу.
    m = ADDITION_TYPE_MAP[type_key]
    source = el.get('source') or _current_table_name['name'] or ''
    lines.append(f'{indent}<{m["tag"]} name="{name}" id="{eid}"{di_attr(el)}>')
    emit_addition_body(lines, el, source, m['type'], name, indent)
    lines.append(f'{indent}</{m["tag"]}>')


def emit_table_addition(lines, type_key, table_name, indent, override=None):
    # Стандартное табличное дополнение (авто-генерация). override — объект отклонений из карты additions.
    m = ADDITION_TYPE_MAP[type_key]
    add_name = f'{table_name}{m["suffix"]}'
    aid = new_id()
    lines.append(f'{indent}<{m["tag"]} name="{add_name}" id="{aid}"{di_attr(override)}>')
    emit_addition_body(lines, override, table_name, m['type'], add_name, indent)
    lines.append(f'{indent}</{m["tag"]}>')


def get_addition_override(additions, type_key):
    # Прочитать override-объект для типа из per-table карты additions (с синонимами).
    if not isinstance(additions, dict):
        return None
    for k in [type_key] + ADDITION_KEY_SYNONYMS[type_key]:
        if k in additions:
            return additions[k]
    return None


# Role-adjustable boolean (xr:Common + 0..N xr:Value name="Role.X").
# Единый механизм платформы: UserVisible (элементы), View/Edit (атрибуты), Use (команды/кнопки).
# Значение DSL: скаляр bool → только <xr:Common>; объект { common, roles:{ Имя: bool } } → +пер-ролевые исключения.
# Имя роли принимаем с/без префикса "Role." (forgiving); на выход всегда с префиксом.


def emit_xr_flag(lines, tag, val, indent):
    if val is None:
        return
    if not isinstance(val, dict):
        flag = to_dsl_bool(val, tag, False)
        lines.append(f"{indent}<{tag}>")
        lines.append(f"{indent}\t<xr:Common>{'true' if flag else 'false'}</xr:Common>")
        lines.append(f"{indent}</{tag}>")
        return
    # объектная форма { common, roles }
    common = to_dsl_bool(val.get('common'), 'common', False)
    lines.append(f"{indent}<{tag}>")
    lines.append(f"{indent}\t<xr:Common>{'true' if common else 'false'}</xr:Common>")
    roles = val.get('roles')
    if roles:
        for rname, rval in roles.items():
            # Forgiving: имя без префикса, с "Role." или кириллическим "Роль." → нормализуем в "Role.".
            # Роль по GUID (заимствованная/расширение — name="<guid>" без префикса) эмитим как есть.
            rn = re.sub(r'^(Role|Роль)\.', '', rname)
            if not re.match(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$', rn):
                rn = "Role." + rn
            lines.append(f"{indent}\t<xr:Value name=\"{rn}\">{'true' if to_dsl_bool(rval, str(rname), False) else 'false'}</xr:Value>")
    lines.append(f"{indent}</{tag}>")


def emit_common_flags(lines, el, indent):
    if (not get_dsl_bool(el, ['visible'], True)) or get_dsl_bool(el, ['hidden'], False):
        lines.append(f"{indent}<Visible>false</Visible>")
    if el.get('userVisible') is not None:
        emit_xr_flag(lines, 'UserVisible', el.get('userVisible'), indent)
    if (not get_dsl_bool(el, ['enabled'], True)) or get_dsl_bool(el, ['disabled'], False):
        lines.append(f"{indent}<Enabled>false</Enabled>")
    if get_dsl_bool(el, ['readOnly'], False):
        lines.append(f"{indent}<ReadOnly>true</ReadOnly>")


# Общие свойства элемента (любой тип, включая Button/cmdBar): default/skip/drag.


def emit_common_element_props(lines, el, indent):
    if get_dsl_bool(el, ['defaultItem'], False):
        lines.append(f"{indent}<DefaultItem>true</DefaultItem>")
    if 'skipOnInput' in el and el['skipOnInput'] is not None:
        siv = 'true' if get_dsl_bool(el, ['skipOnInput'], False) else 'false'
        lines.append(f"{indent}<SkipOnInput>{siv}</SkipOnInput>")
    # EnableStartDrag — фактическое значение (платформа эмитит и явный false, напр. SpreadSheet)
    if el.get('enableStartDrag') is not None:
        lines.append(f'{indent}<EnableStartDrag>{"true" if el["enableStartDrag"] else "false"}</EnableStartDrag>')
    if el.get('fileDragMode'):
        lines.append(f"{indent}<FileDragMode>{el['fileDragMode']}</FileDragMode>")
    # Cell-свойства поля в таблице (общие для Input/Label/Picture/CheckBox): захват «как есть»
    for key, tag in (('showInHeader', 'ShowInHeader'), ('showInFooter', 'ShowInFooter'), ('autoCellHeight', 'AutoCellHeight')):
        if el.get(key) is not None:
            lines.append(f'{indent}<{tag}>{"true" if el[key] else "false"}</{tag}>')
    # Динамический заголовок колонки-группы из данных (HeaderDataPath) — перед HeaderHorizontalAlign (порядок XSD)
    if el.get('headerDataPath'):
        lines.append(f"{indent}<HeaderDataPath>{esc_xml_text(str(el['headerDataPath']))}</HeaderDataPath>")
    if el.get('footerHorizontalAlign'):
        lines.append(f"{indent}<FooterHorizontalAlign>{el['footerHorizontalAlign']}</FooterHorizontalAlign>")
    if el.get('headerHorizontalAlign'):
        lines.append(f"{indent}<HeaderHorizontalAlign>{el['headerHorizontalAlign']}</HeaderHorizontalAlign>")
    # Формат заголовка колонки-группы (ML-текст) — после HeaderHorizontalAlign (порядок XSD)
    if el.get('headerFormat'):
        emit_mltext(lines, indent, 'HeaderFormat', el['headerFormat'])


def emit_picture_ref(lines, val, pic_tag, indent):
    """Картинка-ссылка с прозрачностью (HeaderPicture/FooterPicture/ValuesPicture/Page Picture).
    Платформа ВСЕГДА эмитит <xr:LoadTransparent> → пишем всегда (false по умолчанию).
    Значение: скаляр (Ref) ИЛИ объект {src, loadTransparent, transparentPixel}.
    src с префиксом "abs:" → встроенная картинка <xr:Abs>; иначе <xr:Ref>."""
    if not val:
        return
    tpx = None
    if isinstance(val, str):
        src, lt = val, False
    else:
        src = val.get('src')
        lt = get_dsl_bool(val, ['loadTransparent'], False)
        tpx = val.get('transparentPixel')
    if not src:
        return
    src_str = str(src)
    lines.append(f"{indent}<{pic_tag}>")
    if src_str.startswith('abs:'):
        lines.append(f"{indent}\t<xr:Abs>{esc_xml_text(src_str[4:])}</xr:Abs>")
    else:
        lines.append(f"{indent}\t<xr:Ref>{esc_xml_text(src_str)}</xr:Ref>")
    lines.append(f'{indent}\t<xr:LoadTransparent>{"true" if lt else "false"}</xr:LoadTransparent>')
    if tpx:
        lines.append(f'{indent}\t<xr:TransparentPixel x="{tpx.get("x")}" y="{tpx.get("y")}"/>')
    lines.append(f"{indent}</{pic_tag}>")


def emit_column_pics(lines, el, indent):
    """Картинки заголовка/подвала колонки поля — по схеме сразу после <EditMode>,
    перед тип-специфичными элементами и layout (порядок XDTO строгий именно здесь)."""
    emit_picture_ref(lines, el.get('headerPicture'), 'HeaderPicture', indent)
    emit_picture_ref(lines, el.get('footerPicture'), 'FooterPicture', indent)


def emit_command_picture(lines, pic, elem_lt, indent):
    """<Picture> кнопки/попапа/команды. Дефолт LoadTransparent=true, отклонение false
    (обратная конвенция относительно header/values-картинок). Прощающий ввод:
    принимает скаляр (Ref) ИЛИ объект {src, loadTransparent} — на случай если модель
    опишет картинку объектно по аналогии с headerPicture. elem_lt — legacy
    элемент-уровневый ключ loadTransparent (если в объекте флаг не задан)."""
    if not pic:
        return
    lt = None
    tpx = None
    if isinstance(pic, str):
        src = pic
    else:
        src = pic.get('src')
        if pic.get('loadTransparent') is not None:
            lt = to_dsl_bool(pic.get('loadTransparent'), 'loadTransparent', False)
        tpx = pic.get('transparentPixel')
    if not src:
        return
    if lt is None and elem_lt is not None:
        lt = to_dsl_bool(elem_lt, 'loadTransparent', False)
    src_str = str(src)
    lines.append(f'{indent}<Picture>')
    if src_str.startswith('abs:'):
        lines.append(f'{indent}\t<xr:Abs>{esc_xml_text(src_str[4:])}</xr:Abs>')
    else:
        lines.append(f'{indent}\t<xr:Ref>{esc_xml_text(src_str)}</xr:Ref>')
    lines.append(f'{indent}\t<xr:LoadTransparent>{"false" if lt is False else "true"}</xr:LoadTransparent>')
    if tpx:
        lines.append(f'{indent}\t<xr:TransparentPixel x="{tpx.get("x")}" y="{tpx.get("y")}"/>')
    lines.append(f'{indent}</Picture>')


# --- Оформление элемента: цвета / шрифты / граница (зеркало form-compile.ps1 Emit-Appearance) ---
# Прямые свойства элемента (<TextColor>/<Font>/<Border> + header/footer у полей). Ключи англ.
# camelCase 1:1 с тегами + приём рус. синонимов. Цвет — verbatim-строка (style:/web:/win:/#RRGGBB);
# шрифт — строка-ref/объект-атрибуты; граница — строка-ref/
# объект {width,style}. Порядок тегов — XSD (профиль по базовому типу).


def get_appearance_value(el, canonical):
    if not isinstance(el, dict):
        return None
    if canonical in el:
        return el[canonical]
    lowmap = {k.lower(): k for k in el.keys()}
    if canonical.lower() in lowmap:
        return el[lowmap[canonical.lower()]]
    for syn, canon in APPEARANCE_SYNONYMS.items():
        if canon == canonical and syn in lowmap:
            return el[lowmap[syn]]
    return None


def emit_font_tag(lines, tag, val, indent):
    if isinstance(val, str):
        lines.append(f'{indent}<{tag} ref="{esc_xml(val)}" kind="StyleItem"/>')
        return
    attrs = []
    for a in ('ref', 'faceName', 'height', 'bold', 'italic', 'underline', 'strikeout', 'kind', 'scale'):
        if a in val and val[a] is not None:
            v = val[a]
            if isinstance(v, bool):
                v = 'true' if v else 'false'
            attrs.append(f'{a}="{esc_xml(str(v))}"')
    lines.append(f'{indent}<{tag} {" ".join(attrs)}/>')


def emit_border_tag(lines, val, indent):
    if isinstance(val, str):
        lines.append(f'{indent}<Border ref="{esc_xml(val)}"/>')
        return
    if val.get('ref'):
        lines.append(f'{indent}<Border ref="{esc_xml(str(val["ref"]))}"/>')
        return
    width = val['width'] if val.get('width') is not None else 1
    style = str(val['style']) if 'style' in val else None
    lines.append(f'{indent}<Border width="{width}">')
    if style:
        lines.append(f'{indent}\t<v8ui:style xsi:type="v8ui:ControlBorderType">{esc_xml_text(style)}</v8ui:style>')
    lines.append(f'{indent}</Border>')


# ─────────────────────────────────────────────────────────────────────────────
# Planner design-time <Settings xsi:type="pl:Planner"> — зеркало Emit-PlannerSettings (ps1).


def _pl_get(o, k, default=None):
    if isinstance(o, dict) and o.get(k) is not None:
        return o[k]
    return default


def _pl_bool(v):
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if str(v) == 'True':
        return 'true'
    if str(v) == 'False':
        return 'false'
    return str(v)


def emit_planner_color(lines, tag, o, key, ind):
    lines.append(f'{ind}<pl:{tag}>{esc_xml_text(str(_pl_get(o, key, "auto")))}</pl:{tag}>')


def emit_planner_text(lines, tag, v, ind):
    if v is None or str(v) == '':
        lines.append(f'{ind}<pl:{tag}/>')
    else:
        lines.append(f'{ind}<pl:{tag}>{esc_xml_text(str(v))}</pl:{tag}>')


def test_planner_ref(v):
    return bool(_PLANNER_REF_RE.search(str(v)))


def emit_planner_value(lines, v, ind):
    if v is None or str(v) == '':
        lines.append(f'{ind}<pl:value xsi:nil="true"/>')
        return
    t = 'xr:DesignTimeRef' if test_planner_ref(v) else 'xs:string'
    lines.append(f'{ind}<pl:value xsi:type="{t}">{esc_xml_text(str(v))}</pl:value>')


def emit_planner_font(lines, o, ind):
    f = _pl_get(o, 'font')
    if f is None:
        lines.append(f'{ind}<pl:font kind="AutoFont"/>')
        return
    emit_font_tag(lines, 'pl:font', f, ind)


def emit_planner_border(lines, o, ind, key='border'):
    b = _pl_get(o, key)
    bw = _pl_get(b, 'width', 1) if b else 1
    bs = _pl_get(b, 'style', 'Single') if b else 'Single'
    lines.append(f'{ind}<pl:border width="{bw}">')
    lines.append(f'{ind}\t<v8ui:style xsi:type="v8ui:ControlBorderType">{esc_xml_text(str(bs))}</v8ui:style>')
    lines.append(f'{ind}</pl:border>')


def emit_planner_level(lines, lv, cns, ind):
    li = f'{ind}\t'
    lines.append(f'{ind}<level xmlns="{cns}">')
    lines.append(f'{li}<measure>{esc_xml_text(str(_pl_get(lv, "measure", "Hour")))}</measure>')
    lines.append(f'{li}<interval>{_pl_get(lv, "interval", 1)}</interval>')
    lines.append(f'{li}<show>{_pl_bool(_pl_get(lv, "show", True))}</show>')
    line = _pl_get(lv, 'line')
    lw = _pl_get(line, 'width', 1) if line else 1
    lg = _pl_get(line, 'gap', False) if line else False
    lst = _pl_get(line, 'style', 'Solid') if line else 'Solid'
    lines.append(f'{li}<line width="{lw}" gap="{_pl_bool(lg)}">')
    lines.append(f'{li}\t<v8ui:style xsi:type="v8ui:ChartLineType">{esc_xml_text(str(lst))}</v8ui:style>')
    lines.append(f'{li}</line>')
    lines.append(f'{li}<scaleColor>{esc_xml_text(str(_pl_get(lv, "scaleColor", "auto")))}</scaleColor>')
    lines.append(f'{li}<dayFormatRule>{esc_xml_text(str(_pl_get(lv, "dayFormatRule", "MonthDayWeekDay")))}</dayFormatRule>')
    fmt = _pl_get(lv, 'format')
    if fmt is None:
        fmt = {'#': 'DF="HH:mm"', 'ru': 'DF="HH:mm"'}
    lines.append(f'{li}<format>')
    emit_ml_items(lines, f'{li}\t', fmt)
    lines.append(f'{li}</format>')
    labels = _pl_get(lv, 'labels')
    ticks = _pl_get(labels, 'ticks', 0) if labels else 0
    lines.append(f'{li}<labels>')
    lines.append(f'{li}\t<ticks>{ticks}</ticks>')
    lines.append(f'{li}</labels>')
    lines.append(f'{li}<backColor>{esc_xml_text(str(_pl_get(lv, "backColor", "auto")))}</backColor>')
    lines.append(f'{li}<textColor>{esc_xml_text(str(_pl_get(lv, "textColor", "auto")))}</textColor>')
    lines.append(f'{li}<showPereodicalLabels>{_pl_bool(_pl_get(lv, "showPereodicalLabels", True))}</showPereodicalLabels>')
    lines.append(f'{ind}</level>')


def emit_planner_timescale(lines, ts, ind):
    cns = CHART_NS
    ci = f'{ind}\t'
    lines.append(f'{ind}<pl:timeScale>')
    placement = _pl_get(ts, 'placement', 'Left') if ts else 'Left'
    lines.append(f'{ci}<placement xmlns="{cns}">{esc_xml_text(str(placement))}</placement>')
    levels = _pl_get(ts, 'levels', []) if ts else []
    if not levels:
        levels = [None]
    for lv in levels:
        emit_planner_level(lines, lv, cns, ci)
    transp = _pl_get(ts, 'transparent', False) if ts else False
    lines.append(f'{ci}<transparent xmlns="{cns}">{_pl_bool(transp)}</transparent>')
    tbc = _pl_get(ts, 'backColor', 'auto') if ts else 'auto'
    ttc = _pl_get(ts, 'textColor', 'auto') if ts else 'auto'
    tcl = _pl_get(ts, 'currentLevel', 0) if ts else 0
    lines.append(f'{ci}<backColor xmlns="{cns}">{esc_xml_text(str(tbc))}</backColor>')
    lines.append(f'{ci}<textColor xmlns="{cns}">{esc_xml_text(str(ttc))}</textColor>')
    lines.append(f'{ci}<currentLevel xmlns="{cns}">{tcl}</currentLevel>')
    lines.append(f'{ind}</pl:timeScale>')


def emit_planner_item(lines, it, ind):
    lines.append(f'{ind}<pl:item>')
    ii = f'{ind}\t'
    emit_planner_value(lines, _pl_get(it, 'value'), ii)
    emit_planner_text(lines, 'text', _pl_get(it, 'text', ''), ii)
    emit_planner_text(lines, 'tooltip', _pl_get(it, 'tooltip', ''), ii)
    lines.append(f'{ii}<pl:begin>{_pl_get(it, "begin", "0001-01-01T00:00:00")}</pl:begin>')
    lines.append(f'{ii}<pl:end>{_pl_get(it, "end", "0001-01-01T00:00:00")}</pl:end>')
    emit_planner_color(lines, 'borderColor', it, 'borderColor', ii)
    emit_planner_color(lines, 'backColor', it, 'backColor', ii)
    emit_planner_color(lines, 'textColor', it, 'textColor', ii)
    emit_planner_font(lines, it, ii)
    lines.append(f'{ii}<pl:dimensionValues/>')
    lines.append(f'{ii}<pl:replacementDate>{_pl_get(it, "replacementDate", "0001-01-01T00:00:00")}</pl:replacementDate>')
    lines.append(f'{ii}<pl:deleted>{_pl_bool(_pl_get(it, "deleted", False))}</pl:deleted>')
    iid = _pl_get(it, 'id')
    if iid is None:
        import uuid
        iid = str(uuid.uuid4())
    lines.append(f'{ii}<pl:id>{iid}</pl:id>')
    lines.append(f'{ii}<pl:textFormatted>{_pl_bool(_pl_get(it, "textFormatted", False))}</pl:textFormatted>')
    emit_planner_border(lines, it, ii, 'border')
    lines.append(f'{ii}<pl:editMode>{esc_xml_text(str(_pl_get(it, "editMode", "EnableEdit")))}</pl:editMode>')
    lines.append(f'{ind}</pl:item>')


def emit_planner_dim_element(lines, el, ind):
    lines.append(f'{ind}<pl:item>')
    ii = f'{ind}\t'
    emit_planner_value(lines, _pl_get(el, 'value'), ii)
    emit_planner_text(lines, 'text', _pl_get(el, 'text', ''), ii)
    emit_planner_color(lines, 'borderColor', el, 'borderColor', ii)
    emit_planner_color(lines, 'backColor', el, 'backColor', ii)
    emit_planner_color(lines, 'textColor', el, 'textColor', ii)
    emit_planner_font(lines, el, ii)
    for sub in _pl_get(el, 'elements', []):
        emit_planner_dim_element(lines, sub, ii)
    lines.append(f'{ii}<pl:showOnlySubordinatesAreas>{_pl_bool(_pl_get(el, "showOnlySubordinatesAreas", True))}</pl:showOnlySubordinatesAreas>')
    lines.append(f'{ii}<pl:textFormatted>{_pl_bool(_pl_get(el, "textFormatted", False))}</pl:textFormatted>')
    lines.append(f'{ind}</pl:item>')


def emit_planner_dimension(lines, d, ind):
    lines.append(f'{ind}<pl:dimension>')
    di = f'{ind}\t'
    emit_planner_value(lines, _pl_get(d, 'value'), di)
    emit_planner_text(lines, 'text', _pl_get(d, 'text', ''), di)
    emit_planner_color(lines, 'borderColor', d, 'borderColor', di)
    emit_planner_color(lines, 'backColor', d, 'backColor', di)
    emit_planner_color(lines, 'textColor', d, 'textColor', di)
    emit_planner_font(lines, d, di)
    for el in _pl_get(d, 'elements', []):
        emit_planner_dim_element(lines, el, di)
    lines.append(f'{di}<pl:textFormatted>{_pl_bool(_pl_get(d, "textFormatted", False))}</pl:textFormatted>')
    lines.append(f'{ind}</pl:dimension>')


def emit_planner_settings(lines, pl, ind):
    lines.append(f'{ind}<Settings xmlns:pl="{PLANNER_NS}" xsi:type="pl:Planner">')
    si = f'{ind}\t'
    for it in _pl_get(pl, 'items', []):
        emit_planner_item(lines, it, si)
    for d in _pl_get(pl, 'dimensions', []):
        emit_planner_dimension(lines, d, si)
    emit_planner_color(lines, 'borderColor', pl, 'borderColor', si)
    emit_planner_color(lines, 'backColor', pl, 'backColor', si)
    emit_planner_color(lines, 'textColor', pl, 'textColor', si)
    emit_planner_color(lines, 'lineColor', pl, 'lineColor', si)
    emit_planner_font(lines, pl, si)
    lines.append(f'{si}<pl:beginOfRepresentationPeriod>{_pl_get(pl, "beginOfRepresentationPeriod", "0001-01-01T00:00:00")}</pl:beginOfRepresentationPeriod>')
    lines.append(f'{si}<pl:endOfRepresentationPeriod>{_pl_get(pl, "endOfRepresentationPeriod", "0001-01-01T00:00:00")}</pl:endOfRepresentationPeriod>')
    lines.append(f'{si}<pl:alignElementsOfTimeScale>{_pl_bool(_pl_get(pl, "alignElementsOfTimeScale", True))}</pl:alignElementsOfTimeScale>')
    lines.append(f'{si}<pl:displayTimeScaleWrapHeaders>{_pl_bool(_pl_get(pl, "displayTimeScaleWrapHeaders", True))}</pl:displayTimeScaleWrapHeaders>')
    lines.append(f'{si}<pl:displayWrapHeaders>{_pl_bool(_pl_get(pl, "displayWrapHeaders", True))}</pl:displayWrapHeaders>')
    wfmt = _pl_get(pl, 'timeScaleWrapHeadersFormat')
    if wfmt is None:
        wfmt = {'#': 'DLF="DD"', 'ru': 'DLF="DD"'}
    emit_mltext(lines, si, 'pl:timeScaleWrapHeadersFormat', wfmt)
    lines.append(f'{si}<pl:periodicVariantUnit>{esc_xml_text(str(_pl_get(pl, "periodicVariantUnit", "Day")))}</pl:periodicVariantUnit>')
    lines.append(f'{si}<pl:periodicVariantRepetition>{_pl_get(pl, "periodicVariantRepetition", 1)}</pl:periodicVariantRepetition>')
    lines.append(f'{si}<pl:timeScaleWrapBeginIndent>{_pl_get(pl, "timeScaleWrapBeginIndent", 0)}</pl:timeScaleWrapBeginIndent>')
    lines.append(f'{si}<pl:timeScaleWrapEndIndent>{_pl_get(pl, "timeScaleWrapEndIndent", 0)}</pl:timeScaleWrapEndIndent>')
    emit_planner_timescale(lines, _pl_get(pl, 'timeScale'), si)
    period = _pl_get(pl, 'period')
    if period:
        lines.append(f'{si}<pl:period>')
        lines.append(f'{si}\t<pl:begin>{_pl_get(period, "begin", "0001-01-01T00:00:00")}</pl:begin>')
        lines.append(f'{si}\t<pl:end>{_pl_get(period, "end", "0001-01-01T00:00:00")}</pl:end>')
        lines.append(f'{si}</pl:period>')
    lines.append(f'{si}<pl:displayCurrentDate>{_pl_bool(_pl_get(pl, "displayCurrentDate", True))}</pl:displayCurrentDate>')
    lines.append(f'{si}<pl:itemsTimeRepresentation>{esc_xml_text(str(_pl_get(pl, "itemsTimeRepresentation", "BeginTime")))}</pl:itemsTimeRepresentation>')
    lines.append(f'{si}<pl:itemsBehaviorWhenSpaceInsufficient>{esc_xml_text(str(_pl_get(pl, "itemsBehaviorWhenSpaceInsufficient", "CollapseItems")))}</pl:itemsBehaviorWhenSpaceInsufficient>')
    lines.append(f'{si}<pl:autoMinColumnWidth>{_pl_bool(_pl_get(pl, "autoMinColumnWidth", True))}</pl:autoMinColumnWidth>')
    lines.append(f'{si}<pl:autoMinRowHeight>{_pl_bool(_pl_get(pl, "autoMinRowHeight", True))}</pl:autoMinRowHeight>')
    lines.append(f'{si}<pl:minColumnWidth>{_pl_get(pl, "minColumnWidth", 0)}</pl:minColumnWidth>')
    lines.append(f'{si}<pl:minRowHeight>{_pl_get(pl, "minRowHeight", 0)}</pl:minRowHeight>')
    lines.append(f'{si}<pl:fixDimensionsHeader>{esc_xml_text(str(_pl_get(pl, "fixDimensionsHeader", "auto")))}</pl:fixDimensionsHeader>')
    lines.append(f'{si}<pl:fixTimeScaleHeader>{esc_xml_text(str(_pl_get(pl, "fixTimeScaleHeader", "auto")))}</pl:fixTimeScaleHeader>')
    emit_planner_border(lines, pl, si, 'border')
    lines.append(f'{si}<pl:newItemsTextType>{esc_xml_text(str(_pl_get(pl, "newItemsTextType", "String")))}</pl:newItemsTextType>')
    lines.append(f'{ind}</Settings>')


# ─────────────────────────────────────────────────────────────────────────────
# Chart design-time <Settings xsi:type="d4p1:Chart"> — генерик-эмиттер (зеркало
# Build-ChartNode декомпилятора + Emit-ChartNode ps1).


def emit_chart_node(lines, name, val, ind):
    if name in CHART_ML_FIELDS:
        if val is None or str(val) == '':
            lines.append(f'{ind}<d4p1:{name}/>')
            return
        lines.append(f'{ind}<d4p1:{name}>')
        emit_ml_items(lines, f'{ind}\t', val)
        lines.append(f'{ind}</d4p1:{name}>')
        return
    if isinstance(val, list):
        for e in val:
            emit_chart_node(lines, name, e, ind)
        return
    if isinstance(val, dict):
        keys = list(val.keys())
        if name in CHART_ATTR_FIELDS:
            attrs = ' '.join(f'{k}="{esc_xml(_pl_bool(val[k]) if isinstance(val[k], bool) else str(val[k]))}"' for k in keys)
            lines.append(f'{ind}<d4p1:{name} {attrs}/>')
            return
        if 'gap' in val:
            lines.append(f'{ind}<d4p1:{name} width="{val.get("width")}" gap="{_pl_bool(val.get("gap"))}">')
            lines.append(f'{ind}\t<v8ui:style xsi:type="v8ui:ChartLineType">{esc_xml_text(str(val.get("style")))}</v8ui:style>')
            lines.append(f'{ind}</d4p1:{name}>')
            return
        if 'style' in val and 'width' in val:
            lines.append(f'{ind}<d4p1:{name} width="{val.get("width")}">')
            lines.append(f'{ind}\t<v8ui:style xsi:type="v8ui:ControlBorderType">{esc_xml_text(str(val.get("style")))}</v8ui:style>')
            lines.append(f'{ind}</d4p1:{name}>')
            return
        if any(fk in val for fk in CHART_FONT_KEYS):
            attrs = ' '.join(f'{fk}="{esc_xml(_pl_bool(val[fk]) if isinstance(val[fk], bool) else str(val[fk]))}"' for fk in CHART_FONT_KEYS if fk in val)
            lines.append(f'{ind}<d4p1:{name} {attrs}/>')
            return
        if not keys:
            lines.append(f'{ind}<d4p1:{name}/>')
            return
        lines.append(f'{ind}<d4p1:{name}>')
        for k in keys:
            emit_chart_node(lines, k, val[k], f'{ind}\t')
        lines.append(f'{ind}</d4p1:{name}>')
        return
    if val is None or str(val) == '':
        lines.append(f'{ind}<d4p1:{name}/>')
        return
    if isinstance(val, bool):
        lines.append(f'{ind}<d4p1:{name}>{_pl_bool(val)}</d4p1:{name}>')
        return
    lines.append(f'{ind}<d4p1:{name}>{esc_xml_text(str(val))}</d4p1:{name}>')


def emit_chart_settings(lines, chart, ind, ctype='d4p1:Chart'):
    lines.append(f'{ind}<Settings xmlns:d4p1="{CHART_NS}" xsi:type="{ctype}">')
    for k in list(chart.keys()):
        emit_chart_node(lines, k, chart[k], f'{ind}\t')
    lines.append(f'{ind}</Settings>')


def emit_appearance(lines, el, indent, profile='field'):
    if not isinstance(el, dict):
        return
    order = {'decoration': APP_ORDER_DECORATION, 'button': APP_ORDER_BUTTON}.get(profile, APP_ORDER_FIELD)
    for key in order:
        val = get_appearance_value(el, key)
        if val is None or (isinstance(val, str) and val == ''):
            continue
        tag, kind = APPEARANCE_SPEC[key]
        if kind == 'color':
            lines.append(f'{indent}<{tag}>{esc_xml_text(str(val))}</{tag}>')
        elif kind == 'font':
            emit_font_tag(lines, tag, val, indent)
        else:
            emit_border_tag(lines, val, indent)


# Простые скаляры элемента (pass-through, зеркало $script:genericScalars). kind bool/value.


def emit_generic_scalars(lines, el, indent):
    for tag, key, kind in GENERIC_SCALARS:
        if key not in el or el[key] is None:
            continue
        if kind == 'bool':
            lines.append(f'{indent}<{tag}>{"true" if el[key] else "false"}</{tag}>')
        else:
            v = str(el[key])
            if v == '':
                continue
            lines.append(f'{indent}<{tag}>{esc_xml_text(v)}</{tag}>')


def emit_layout(lines, el, indent, skip_height=False, multi_line_default=False):
    # Общие layout-свойства — применимы ко всем элементам. Порядок согласован
    # с историческим выводом input/label, чтобы не сдвигать существующие снапшоты.
    # skip_height: подавить <Height> (зарезервирован; Table теперь эмитит <Height> generic-ом + свой <HeightInTableRows>).
    # multi_line_default: input без явного autoMaxWidth при multiLine → AutoMaxWidth=false.
    # CommandSet (отключённые команды редактора) — общее свойство поля; в схеме рано (после TitleLocation).
    if el.get('excludedCommands') and len(el['excludedCommands']) > 0:
        lines.append(f'{indent}<CommandSet>')
        for cmd in el['excludedCommands']:
            lines.append(f'{indent}\t<ExcludedCommand>{cmd}</ExcludedCommand>')
        lines.append(f'{indent}</CommandSet>')
    emit_common_element_props(lines, el, indent)
    if 'autoMaxWidth' in el:
        if (not get_dsl_bool(el, ['autoMaxWidth'], True)):
            lines.append(f"{indent}<AutoMaxWidth>false</AutoMaxWidth>")
    elif multi_line_default:
        lines.append(f"{indent}<AutoMaxWidth>false</AutoMaxWidth>")
    if el.get('maxWidth') is not None:
        lines.append(f"{indent}<MaxWidth>{el['maxWidth']}</MaxWidth>")
    if (not get_dsl_bool(el, ['autoMaxHeight'], True)):
        lines.append(f"{indent}<AutoMaxHeight>false</AutoMaxHeight>")
    if el.get('maxHeight') is not None:
        lines.append(f"{indent}<MaxHeight>{el['maxHeight']}</MaxHeight>")
    if el.get('width'):
        lines.append(f"{indent}<Width>{el['width']}</Width>")
    if not skip_height and el.get('height'):
        lines.append(f"{indent}<Height>{el['height']}</Height>")
    if el.get('horizontalStretch') is not None:
        lines.append(f'{indent}<HorizontalStretch>{"true" if el["horizontalStretch"] else "false"}</HorizontalStretch>')
    if el.get('verticalStretch') is not None:
        lines.append(f'{indent}<VerticalStretch>{"true" if el["verticalStretch"] else "false"}</VerticalStretch>')
    if el.get('groupHorizontalAlign'):
        lines.append(f"{indent}<GroupHorizontalAlign>{el['groupHorizontalAlign']}</GroupHorizontalAlign>")
    if el.get('groupVerticalAlign'):
        lines.append(f"{indent}<GroupVerticalAlign>{el['groupVerticalAlign']}</GroupVerticalAlign>")
    if el.get('horizontalAlign'):
        lines.append(f"{indent}<HorizontalAlign>{el['horizontalAlign']}</HorizontalAlign>")
    emit_generic_scalars(lines, el, indent)


def title_from_name(name):
    """СуммаДокумента → 'Сумма документа'. НДСВключен → 'НДС включен'."""
    if not name:
        return ''
    s = re.sub(r'([А-ЯA-Z])([А-ЯA-Z][а-яa-z])', r'\1 \2', name)
    s = re.sub(r'([а-яa-z0-9])([А-ЯA-Z])', r'\1 \2', s)
    parts = s.split(' ')
    if not parts:
        return s
    out = [parts[0]]
    for p in parts[1:]:
        out.append(p if (len(p) > 1 and p.isupper()) else p.lower())
    return ' '.join(out)


def emit_title(lines, el, name, indent, auto=False):
    # Нет ключа title → авто-вывод из имени (помощь модели).
    # Явный title "" (или None) → подавить. Явный непустой → как есть.
    if 'title' in el:
        if el.get('title'):
            emit_mltext(lines, indent, 'Title', el['title'])
    elif auto and name:
        emit_mltext(lines, indent, 'Title', title_from_name(name))
    # ToolTip элемента (всплывающая подсказка) — по схеме сразу после Title.
    if el.get('tooltip'):
        emit_mltext(lines, indent, 'ToolTip', el['tooltip'])
    # ToolTipRepresentation — режим показа подсказки (None/Button/ShowBottom/…), после ToolTip.
    if el.get('tooltipRepresentation'):
        lines.append(f'{indent}<ToolTipRepresentation>{el["tooltipRepresentation"]}</ToolTipRepresentation>')


def map_title_loc(v):
    return _TITLE_LOC_MAP.get(str(v).lower(), str(v))


def emit_title_location(lines, el, indent, smart_default):
    # Нет ключа → умный дефолт (Right/None), эмитится. "" → подавить (дефолт платформы).
    # Значение → эмитить с маппингом регистра.
    if 'titleLocation' in el:
        if el.get('titleLocation'):
            lines.append(f"{indent}<TitleLocation>{map_title_loc(el['titleLocation'])}</TitleLocation>")
    elif smart_default:
        lines.append(f"{indent}<TitleLocation>{smart_default}</TitleLocation>")


# --- Type emitter ---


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


def emit_single_type(lines, type_str, indent):
    type_str = resolve_type_str(type_str)
    # TypeId — тип, заданный глобальным стабильным GUID (<v8:TypeId>, не <v8:Type>). Платформа так
    # сериализует типы, чьё имя в этом контексте недоступно (определяемые/характеристики). GUID
    # глобально стабилен → эмитим verbatim (как роль-по-GUID). Маркер декомпилятора: 'typeid:GUID'.
    m = re.match(r'^typeid:([0-9a-fA-F-]{36})$', type_str)
    if m:
        lines.append(f'{indent}<v8:TypeId>{m.group(1)}</v8:TypeId>')
        return
    # boolean
    if type_str.lower() == 'boolean':
        lines.append(f'{indent}<v8:Type>xs:boolean</v8:Type>')
        return

    # Примитивы: string / decimal / date / dateTime / time. Голое число реквизита формы — 10,0,
    # голая строка — неограниченная.
    prim = parse_primitive_type(type_str, 10, 0, 0)
    if prim:
        if prim.get('error'):
            raise ValueError(prim['error'])
        if prim['kind'] == 'String':
            lines.append(f'{indent}<v8:Type>xs:string</v8:Type>')
            lines.append(f'{indent}<v8:StringQualifiers>')
            lines.append(f'{indent}\t<v8:Length>{prim["length"]}</v8:Length>')
            lines.append(f'{indent}\t<v8:AllowedLength>{prim["allowed"]}</v8:AllowedLength>')
            lines.append(f'{indent}</v8:StringQualifiers>')
        elif prim['kind'] == 'Number':
            lines.append(f'{indent}<v8:Type>xs:decimal</v8:Type>')
            lines.append(f'{indent}<v8:NumberQualifiers>')
            lines.append(f'{indent}\t<v8:Digits>{prim["digits"]}</v8:Digits>')
            lines.append(f'{indent}\t<v8:FractionDigits>{prim["fraction"]}</v8:FractionDigits>')
            lines.append(f'{indent}\t<v8:AllowedSign>{prim["sign"]}</v8:AllowedSign>')
            lines.append(f'{indent}</v8:NumberQualifiers>')
        else:
            lines.append(f'{indent}<v8:Type>xs:dateTime</v8:Type>')
            lines.append(f'{indent}<v8:DateQualifiers>')
            lines.append(f'{indent}\t<v8:DateFractions>{prim["fractions"]}</v8:DateFractions>')
            lines.append(f'{indent}</v8:DateQualifiers>')
        return

    # V8 types
    if type_str in V8_TYPES:
        lines.append(f'{indent}<v8:Type>{V8_TYPES[type_str]}</v8:Type>')
        return

    # UI types
    if type_str in UI_TYPES:
        lines.append(f'{indent}<v8:Type>{UI_TYPES[type_str]}</v8:Type>')
        return

    # DCS types
    if type_str.startswith('DataComposition'):
        if type_str in DCS_MAP:
            lines.append(f'{indent}<v8:Type>{DCS_MAP[type_str]}</v8:Type>')
            return

    # Голые конфигурационные типы (cfg: без .Имя): дин-список, набор констант, общий объект отчёта.
    # Корпус (acc+erp 8.3.24): DynamicList 5205, ConstantsSet 103, ReportObject 10.
    if type_str in ('DynamicList', 'ConstantsSet', 'ReportObject'):
        lines.append(f'{indent}<v8:Type>cfg:{type_str}</v8:Type>')
        return

    # TypeSet (набор типов) → <v8:TypeSet>: определяемый тип / характеристика (именованные)
    # + «любая ссылка вида» (голый ref-вид без .Имя). Развязка с обычным типом — по наличию точки.
    if re.match(r'^(DefinedType|Characteristic)\.', type_str):
        lines.append(f'{indent}<v8:TypeSet>cfg:{type_str}</v8:TypeSet>')
        return
    if re.match(r'^(AnyRef|AnyIBRef|CatalogRef|DocumentRef|EnumRef|ExchangePlanRef|TaskRef|BusinessProcessRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|ChartOfCalculationTypesRef)$', type_str):
        lines.append(f'{indent}<v8:TypeSet>cfg:{type_str}</v8:TypeSet>')
        return

    # cfg: references
    if CFG_REF_PATTERN.match(type_str):
        lines.append(f'{indent}<v8:Type>cfg:{type_str}</v8:Type>')
        return

    # Спец-типы платформы с собственным namespace (объявляется ЛОКАЛЬНО на <v8:Type>).
    # Префикс d5p1 неоднозначен (5 разных URI), поэтому маппинг по полному значению типа.
    # К таким типам привязаны спец-поля: mxl→SpreadSheetDocumentField, fd→FormattedDocumentField,
    # d5p1:TextDocument→TextDocumentField, pdfdoc→PDF, pl→Planner, chart/geo/graphscheme/data-analysis.
    special_type_ns = {
        "mxl:SpreadsheetDocument": "http://v8.1c.ru/8.2/data/spreadsheet",
        "fd:FormattedDocument": "http://v8.1c.ru/8.2/data/formatted-document",
        "d5p1:TextDocument": "http://v8.1c.ru/8.1/data/txtedt",
        "d5p1:Chart": "http://v8.1c.ru/8.2/data/chart",
        "d5p1:GanttChart": "http://v8.1c.ru/8.2/data/chart",
        "d5p1:Dendrogram": "http://v8.1c.ru/8.2/data/chart",
        "d5p1:FlowchartContextType": "http://v8.1c.ru/8.2/data/graphscheme",
        "d5p1:DataAnalysisTimeIntervalUnitType": "http://v8.1c.ru/8.2/data/data-analysis",
        "d5p1:GeographicalSchema": "http://v8.1c.ru/8.2/data/geo",
        "pdfdoc:PDFDocument": "http://v8.1c.ru/8.3/data/pdf",
        "pl:Planner": "http://v8.1c.ru/8.3/data/planner",
    }
    if type_str in special_type_ns:
        pref = type_str.split(':', 1)[0]
        lines.append(f'{indent}<v8:Type xmlns:{pref}="{special_type_ns[type_str]}">{type_str}</v8:Type>')
        return

    # Fallback with validation
    if type_str in KNOWN_INVALID_TYPES:
        raise ValueError(f"Invalid form attribute type '{type_str}': {KNOWN_INVALID_TYPES[type_str]}")
    # Платформенный тип с префиксом (v8:/v8ui:/xs:/dcs*:) — verbatim (напр. v8:UUID, v8:StandardPeriod).
    if re.match(r'^(v8|v8ui|xs|ent|style|sys|web|win|dcs\w*):', type_str):
        lines.append(f'{indent}<v8:Type>{type_str}</v8:Type>')
    elif '.' in type_str:
        lines.append(f'{indent}<v8:Type>cfg:{type_str}</v8:Type>')
    else:
        print(f"WARNING: Unrecognized bare type '{type_str}' — will be emitted without namespace prefix", file=sys.stderr)
        lines.append(f'{indent}<v8:Type>{type_str}</v8:Type>')


def emit_type(lines, type_str, indent, tag="Type", tag_attrs=""):
    # tag/tag_attrs — обёртка (по умолчанию <Type>); для valueType ValueList вызывается с
    # tag="Settings", tag_attrs=' xsi:type="v8:TypeDescription"'.
    if not type_str:
        lines.append(f'{indent}<{tag}{tag_attrs}/>')
        return

    type_string = str(type_str)
    parts = [p.strip() for p in re.split(r'[|+]', type_string)]

    lines.append(f'{indent}<{tag}{tag_attrs}>')
    for part in parts:
        emit_single_type(lines, part, f'{indent}\t')
    lines.append(f'{indent}</{tag}>')


# --- Element emitters ---


def normalize_element_type_synonyms(el):
    # Silent synonyms: model often writes XML name or Russian (ПолеПереключателя/RadioButtonField → radio).
    # commandBar/autoCommandBar/КоманднаяПанель → тип-элемент ТОЛЬКО при строковом значении (имя).
    for src, dst in ELEMENT_TYPE_SYNONYMS.items():
        if src in el and dst not in el:
            if src in STR_ONLY_TYPE_SYNONYMS and not isinstance(el[src], str):
                continue
            el[dst] = el.pop(src)


# --- Перечисления свойств формы (генерируется) ---
# Значения свойств-перечислений элементов формы и корня (ключ «Тип.Свойство» или общий «Свойство»).
# Источник — XSD xcf-logform 2.10–2.21, сверено с корпусом БП/ERP 8.3.24 (17036 форм, расхождений нет)
# и загрузкой в 8.3.24. Перегенерировать: python debug/form-dsl-revision/gen_enum_table.py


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

# Значение из соседнего перечисления того же свойства (у кнопки PictureAndText, у команды TextPicture) →
# значение этого типа. Только ввод DSL: в XML такое значение платформа не загружает


def resolve_enum_input_synonym(typ, tag, value):
    syn = enum_input_synonyms.get(f'{typ}.{tag}') or {}
    return next((b for a, b in syn.items() if a.lower() == value.lower()), value)


# Значения перечислений в выводе эмиттера — к каноническому виду (normalize_enum_value): простой тег
# элемента формы известного типа или корня формы. Регистр и старые имена исправляются молча,
# неизвестное значение — ошибка с перечнем допустимых. root_type — тип для тегов прямо под корнем
# фрагмента (свойства формы во фрагменте form-edit). Значение-умолчание типа (enum_default_values) — тег
# не пишется, как не пишет его платформа; keep_defaults оставляет такие теги (проба set в form-edit).


def normalize_enum_tags(text, root_type='', keep_defaults=False):
    global obj_type
    crlf = '\r\n' in text
    lines = text.replace('\r\n', '\n').split('\n')
    stack = []
    for i, line in enumerate(lines):
        m = re.fullmatch(r'\t*</([A-Za-z_][\w.:-]*)>', line)
        if m:
            if stack and stack[-1][0] == m.group(1):
                stack.pop()
            continue
        m = re.fullmatch(r'(\t*)<([A-Za-z_][\w.:-]*)(\s[^>]*)?>', line)
        if m and not line.endswith('/>'):
            stack.append((m.group(2), len(m.group(1)), m.group(3) or ''))
            continue
        if not stack:
            continue
        m = re.fullmatch(r'(\t*)<([A-Za-z]\w*)>([^<]+)</([A-Za-z]\w*)>', line)
        if not m or m.group(2) != m.group(4):
            continue
        name, ind, attrs = stack[-1]
        if len(m.group(1)) != ind + 1:
            continue
        if len(stack) == 1:
            ptype = 'Form' if name == 'Form' else root_type
        else:
            ptype = name
        if not ptype or ptype not in enum_scope_types:
            continue
        # Settings — только настройки динамического списка (у ValueList/Planner/Chart свои), как в form-validate
        if ptype == 'Settings' and 'xsi:type="DynamicList"' not in attrs:
            continue
        obj_type = ptype
        tag = m.group(2)
        v = normalize_enum_value(tag, resolve_enum_input_synonym(ptype, tag, m.group(3)))
        if not keep_defaults and enum_default_values.get(f'{ptype}.{tag}') == v:
            lines[i] = None
            continue
        if v != m.group(3):
            lines[i] = f'{m.group(1)}<{tag}>{v}</{tag}>'
    out = '\n'.join(l for l in lines if l is not None)
    return out.replace('\n', '\r\n') if crlf else out


# --- Канонический порядок дочерних тегов элемента ---
# В каком порядке платформа пишет свойства и вложенные узлы элемента формы. Построено по корпусу
# выгрузок (БП и ERP, 8.3.24, 17036 форм): для каждого типа элемента — граф «тег A раньше тега B»,
# противоречий нет. Эмиттер пишет теги в этом порядке — иначе первая же выгрузка из базы их переставит.


def get_child_rank(parent_tag, child_tag):
    return CHILD_RANK.get(parent_tag, {}).get(child_tag, -1)


def sort_element_tag_order(text):
    crlf = '\r\n' in text
    lines = text.replace('\r\n', '\n').split('\n')
    _sort_tag_blocks(lines, 0, len(lines), '')
    out = '\n'.join(lines)
    return out.replace('\n', '\r\n') if crlf else out


def _tag_block_end(lines, i, ind, name):
    line = lines[i]
    if line.endswith('/>') and '</' not in line:
        return i + 1
    if line.endswith('</' + name + '>'):
        return i + 1
    if re.fullmatch(r'\t*<' + re.escape(name) + r'(\s[^>]*)?>', line):
        close = ind + '</' + name + '>'
        j = i + 1
        while j < len(lines) and lines[j] != close:
            j += 1
        return j + 1
    # многострочный текст — до строки, которая кончается закрывающим тегом
    j = i + 1
    while j < len(lines) and not lines[j - 1].endswith('</' + name + '>'):
        j += 1
    return j


def _sort_tag_blocks(lines, lo, hi, parent):
    ind = None
    for i in range(lo, hi):
        m = re.match(r'^(\t*)<[A-Za-z_]', lines[i])
        if m:
            ind = m.group(1)
            break
    if ind is None:
        return
    blocks = []
    i = lo
    while i < hi:
        m = _TAG_OPEN_RE.match(lines[i])
        if m and m.group(1) == ind:
            e = _tag_block_end(lines, i, ind, m.group(2))
            blocks.append((m.group(2), i, e))
            i = e
        else:
            i += 1
    for name, s, e in blocks:
        if e - s > 2 and re.fullmatch(r'\t*<' + re.escape(name) + r'(\s[^>]*)?>', lines[s]):
            _sort_tag_blocks(lines, s + 1, e - 1, name)
    if len(blocks) < 2 or not parent:
        return
    ptag = parent.split(':')[-1]
    if ptag not in CHILD_TAG_ORDER:
        return
    a, z = blocks[0][1], blocks[-1][2]
    if sum(e - s for _, s, e in blocks) != z - a:
        return   # между детьми есть посторонние строки — не трогаем
    last = -1
    keyed = []
    for k, (name, s, e) in enumerate(blocks):
        r = get_child_rank(ptag, name.split(':')[-1])
        if r < 0:
            r = last
        last = r
        keyed.append(((r + 1) * 100000 + k, k))
    srt = sorted(keyed)
    if [k for _, k in srt] == list(range(len(srt))):
        return
    seq = []
    for _, k in srt:
        _, s, e = blocks[k]
        seq += lines[s:e]
    lines[a:z] = seq


def emit_element(lines, el, indent, in_cmd_bar=False):
    # Companion-панели (объект/массив-значение) → commandBar/contextMenu, до тип-синонимов.
    normalize_panel_synonyms(el)

    # Синонимы типа (XML-имя, русское имя) → канонический ключ DSL
    normalize_element_type_synonyms(el)

    # Синонимы ключей-свойств (русские имена 1С → канон. англ.). Case/space-insensitive.
    # Канон побеждает: если задан и русский, и англ. ключ — англ. остаётся, русский отбрасываем.
    for p_name in list(el.keys()):
        norm = p_name.replace(' ', '').lower()
        canon = PROP_SYNONYMS.get(norm)
        if canon and p_name != canon:
            val = el.pop(p_name)
            if canon not in el:
                el[canon] = val

    type_key = None
    for key in TYPE_KEYS:
        if el.get(key) is not None:
            type_key = key
            break

    if not type_key:
        print("WARNING: Unknown element type, skipping", file=sys.stderr)
        return

    # Validate known keys (внутренние маркеры на _ пропускаем). Оформление (цвета/шрифты/граница)
    # проверяем против самих структур appearance — канонические ключи + forgiving-синонимы, чтобы
    # allowlist не дрейфовал при добавлении новых.
    for p_name in el.keys():
        if p_name.startswith('_'):
            continue
        if p_name not in KNOWN_KEYS and p_name not in APPEARANCE_SPEC and p_name not in APPEARANCE_SYNONYMS \
                and p_name not in GENERIC_SCALAR_KEYS:
            print(f"WARNING: Element '{el.get(type_key, '')}': unknown key '{p_name}' -- ignored. Check SKILL.md for valid keys.", file=sys.stderr)

    name = get_element_name(el, type_key)
    _ensure_unique(name, _seen_element_names, 'element')
    eid = new_id()

    emitters = {
        'group': emit_group,
        'columnGroup': emit_column_group,
        'buttonGroup': emit_button_group,
        'input': emit_input,
        'check': emit_check,
        'radio': emit_radio_button_field,
        'label': emit_label,
        'labelField': emit_label_field,
        'table': emit_table,
        'pages': emit_pages,
        'page': emit_page,
        'button': emit_button,
        'picture': emit_picture_decoration,
        'picField': emit_picture_field,
        'calendar': emit_calendar,
        'cmdBar': emit_command_bar,
        'popup': emit_popup,
        'searchString':  lambda lines, el, name, eid, indent: emit_addition(lines, el, name, eid, 'searchString', indent),
        'viewStatus':    lambda lines, el, name, eid, indent: emit_addition(lines, el, name, eid, 'viewStatus', indent),
        'searchControl': lambda lines, el, name, eid, indent: emit_addition(lines, el, name, eid, 'searchControl', indent),
        'spreadsheet':   lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'SpreadSheetDocumentField', 'spreadsheet'),
        'html':          lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'HTMLDocumentField', 'html'),
        'textDoc':       lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'TextDocumentField', 'textDoc'),
        'formattedDoc':  lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'FormattedDocumentField', 'formattedDoc'),
        'progressBar':   lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'ProgressBarField', 'progressBar'),
        'trackBar':      lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'TrackBarField', 'trackBar'),
        'chart':           lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'ChartField', 'chart'),
        'graphicalSchema': lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'GraphicalSchemaField', 'graphicalSchema'),
        'planner':         lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'PlannerField', 'planner'),
        'periodField':     lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'PeriodField', 'periodField'),
        'dendrogram':      lambda lines, el, name, eid, indent: emit_simple_field(lines, el, name, eid, indent, 'DendrogramField', 'dendrogram'),
        'ganttChart':      emit_gantt_chart,
    }

    emitter = emitters.get(type_key)
    if emitter:
        if type_key == 'button':
            emitter(lines, el, name, eid, indent, in_cmd_bar=in_cmd_bar)
        else:
            emitter(lines, el, name, eid, indent)


def _warn_unrecognized(key, raw, valid, owner):
    # drop-on-miss enum: значение не распознано → тег не эмитится. Громко, чтобы автор увидел потерю.
    print(f"[WARN] Unrecognized {key} '{raw}' on '{owner}'. Valid values: {', '.join(valid)}. Value ignored.")


def emit_group(lines, el, name, eid, indent):
    lines.append(f'{indent}<UsualGroup name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    emit_title(lines, el, name, inner)

    # Group orientation
    # Group orientation (направление). Legacy: group:'collapsible' = Vertical + behavior collapsible.
    group_val = str(el.get('group', '')).lower()
    orientation_map = {
        'horizontal': 'Horizontal',
        'vertical': 'Vertical',
        'alwayshorizontal': 'AlwaysHorizontal',
        'alwaysvertical': 'Vertical',  # старое написание; у группы такого значения нет
        'horizontalifpossible': 'HorizontalIfPossible',
        'collapsible': 'Vertical',
    }
    orientation = orientation_map.get(group_val)
    if orientation:
        lines.append(f'{inner}<Group>{orientation}</Group>')
    elif group_val:
        _warn_unrecognized('group orientation', el.get('group'), ('vertical', 'horizontalIfPossible', 'alwaysHorizontal'), name)

    # Behavior: ключ behavior (usual/collapsible/popup) → <Behavior>; отсутствие = Авто (не эмитим).
    behavior_val = str(el['behavior']).lower() if el.get('behavior') else ('collapsible' if group_val == 'collapsible' else None)
    bmap = {'usual': 'Usual', 'collapsible': 'Collapsible', 'popup': 'PopUp'}
    if behavior_val and behavior_val in bmap:
        lines.append(f'{inner}<Behavior>{bmap[behavior_val]}</Behavior>')
    elif el.get('behavior') and behavior_val not in bmap:
        _warn_unrecognized('behavior', el.get('behavior'), ('collapsible', 'popup'), name)
    # Collapsed — у Collapsible и PopUp (не привязано к одному behavior)
    if get_dsl_bool(el, ['collapsed'], False):
        lines.append(f'{inner}<Collapsed>true</Collapsed>')

    # Representation
    if el.get('representation'):
        repr_map = {
            'none': 'None',
            'normal': 'NormalSeparation',
            'weak': 'WeakSeparation',
            'strong': 'StrongSeparation',
        }
        repr_val = repr_map.get(str(el['representation']), str(el['representation']))
        lines.append(f'{inner}<Representation>{repr_val}</Representation>')

    # Использование текущей строки группы (после Representation, порядок XSD)
    if el.get('currentRowUse'):
        lines.append(f'{inner}<CurrentRowUse>{el["currentRowUse"]}</CurrentRowUse>')

    # ShowTitle
    # Обычная группа без showTitle: заголовок показан, если он задан (title или titleDataPath), иначе скрыт — служебная группа
    # раскладки без заголовка давала бы пустую строку-заголовок (умолчание платформы — показан).
    # У сворачиваемой/всплывающей заголовок — переключатель: умолчание платформы, пишется лишь явный false.
    if behavior_val in ('collapsible', 'popup'):
        if el.get('showTitle') is not None and not el['showTitle']:
            lines.append(f'{inner}<ShowTitle>false</ShowTitle>')
    elif el.get('showTitle') is not None:
        if str(el['showTitle']).lower() != 'true':
            lines.append(f'{inner}<ShowTitle>false</ShowTitle>')
    elif not el.get('title') and not el.get('titleDataPath'):
        lines.append(f'{inner}<ShowTitle>false</ShowTitle>')
    # Заголовок свёрнутого представления (collapsible/popup) — мультиязычный текст
    if el.get('collapsedTitle'):
        emit_mltext(lines, inner, 'CollapsedRepresentationTitle', el['collapsedTitle'])

    # United
    if (not get_dsl_bool(el, ['united'], True)):
        lines.append(f'{inner}<United>false</United>')

    # Формат значения пути к данным заголовка (<Format>; парный к titleDataPath группы)
    if el.get('format'):
        emit_mltext(lines, inner, 'Format', el['format'])
    if el.get('editFormat'):
        emit_mltext(lines, inner, 'EditFormat', el['editFormat'])

    emit_common_flags(lines, el, inner)
    emit_layout(lines, el, inner)

    # Оформление (цвета/шрифты/граница) — перед компаньоном
    emit_appearance(lines, el, inner, 'field')

    # Companion: ExtendedTooltip
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))
    emit_events(lines, el, name, inner, 'UsualGroup')

    # Children
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t')
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</UsualGroup>')


def emit_column_group(lines, el, name, eid, indent):
    lines.append(f'{indent}<ColumnGroup name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    warn_events_ignored(el, 'ColumnGroup', name)

    emit_title(lines, el, name, inner)

    group_val = str(el.get('columnGroup', '')).lower()
    orientation_map = {
        'horizontal': 'Horizontal',
        'vertical': 'Vertical',
        'incell': 'InCell',
    }
    orientation = orientation_map.get(group_val)
    if orientation:
        lines.append(f'{inner}<Group>{orientation}</Group>')
    elif group_val:
        _warn_unrecognized('columnGroup orientation', el.get('columnGroup'), ('vertical', 'horizontal', 'inCell'), name)

    # ShowTitle=true — умолчание платформы (в корпусе только false): пишем лишь false
    if el.get('showTitle') is not None and not el['showTitle']:
        lines.append(f'{inner}<ShowTitle>false</ShowTitle>')
    # showInHeader эмитится общим emit_common_element_props (через emit_layout)

    emit_common_flags(lines, el, inner)
    emit_layout(lines, el, inner)

    # Картинка заголовка колонки-группы (после ShowInHeader/Layout, перед оформлением — порядок XSD)
    emit_column_pics(lines, el, inner)

    # Оформление (цвета/шрифты/граница) — перед компаньоном
    emit_appearance(lines, el, inner, 'field')

    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t')
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</ColumnGroup>')


def emit_input(lines, el, name, eid, indent):
    lines.append(f'{indent}<InputField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('titleLocation'):
        loc = map_title_loc(el['titleLocation'])
        lines.append(f'{inner}<TitleLocation>{loc}</TitleLocation>')

    if el.get('multiLine') is not None:
        lines.append(f'{inner}<MultiLine>{"true" if el["multiLine"] else "false"}</MultiLine>')
    if el.get('passwordMode') is not None:
        lines.append(f'{inner}<PasswordMode>{"true" if el["passwordMode"] else "false"}</PasswordMode>')
    # ChoiceButton — захват «как есть» (платформа эмитит явное значение; ref-поля выводят сама,
    # декомпилятор фиксирует факт. значение). Нет ключа → не эмитим (не додумываем по событию).
    if el.get('choiceButton') is not None:
        lines.append(f'{inner}<ChoiceButton>{"true" if el["choiceButton"] else "false"}</ChoiceButton>')
    # Кнопки поля ввода — захват «как есть» (платформа эмитит явное значение, в т.ч. false)
    if el.get('clearButton') is not None:
        lines.append(f'{inner}<ClearButton>{"true" if el["clearButton"] else "false"}</ClearButton>')
    if el.get('spinButton') is not None:
        lines.append(f'{inner}<SpinButton>{"true" if el["spinButton"] else "false"}</SpinButton>')
    if el.get('dropListButton') is not None:
        lines.append(f'{inner}<DropListButton>{"true" if el["dropListButton"] else "false"}</DropListButton>')
    if el.get('choiceListButton') is not None:
        lines.append(f'{inner}<ChoiceListButton>{"true" if el["choiceListButton"] else "false"}</ChoiceListButton>')
    if el.get('markIncomplete') is not None:
        lines.append(f'{inner}<AutoMarkIncomplete>{"true" if el["markIncomplete"] else "false"}</AutoMarkIncomplete>')
    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')
    emit_column_pics(lines, el, inner)
    if (not get_dsl_bool(el, ['textEdit'], True)):
        lines.append(f'{inner}<TextEdit>false</TextEdit>')
    # InputField-специфичные скаляры (захват «как есть»: платформа эмитит явное не-дефолтное значение)
    for key, tag in (('wrap', 'Wrap'), ('openButton', 'OpenButton'), ('listChoiceMode', 'ListChoiceMode'),
                     ('extendedEditMultipleValues', 'ExtendedEditMultipleValues'), ('chooseType', 'ChooseType'),
                     ('quickChoice', 'QuickChoice'), ('autoChoiceIncomplete', 'AutoChoiceIncomplete')):
        if el.get(key) is not None:
            lines.append(f'{inner}<{tag}>{"true" if el[key] else "false"}</{tag}>')
    # Ограничение доступных типов (поле на составном типе): домен типов + явный набор.
    # availableTypes — формат типа реквизита (§type); emit_type сам разбирает мультитип "a | b".
    if el.get('typeDomainEnabled') is not None:
        lines.append(f'{inner}<TypeDomainEnabled>{"true" if el["typeDomainEnabled"] else "false"}</TypeDomainEnabled>')
    if el.get('availableTypes'):
        emit_type(lines, el['availableTypes'], inner, tag='AvailableTypes')
    # InputField-специфичные value-скаляры
    for key, tag in (('choiceForm', 'ChoiceForm'), ('choiceHistoryOnInput', 'ChoiceHistoryOnInput'),
                     ('choiceFoldersAndItems', 'ChoiceFoldersAndItems'), ('footerDataPath', 'FooterDataPath')):
        if el.get(key):
            lines.append(f'{inner}<{tag}>{esc_xml_text(str(el[key]))}</{tag}>')
    # MinValue/MaxValue — типизированное. JSON-число → xs:decimal, строка → xs:string (тип сохранён декомпилятором).
    for key, tag in (('minValue', 'MinValue'), ('maxValue', 'MaxValue')):
        if el.get(key) is not None:
            mvt = 'xs:string' if isinstance(el[key], str) else 'xs:decimal'
            lines.append(f'{inner}<{tag} xsi:type="{mvt}">{esc_xml_text(str(el[key]))}</{tag}>')
    if el.get('choiceButtonRepresentation'):
        lines.append(f'{inner}<ChoiceButtonRepresentation>{el["choiceButtonRepresentation"]}</ChoiceButtonRepresentation>')
    emit_picture_ref(lines, el.get('choiceButtonPicture'), 'ChoiceButtonPicture', inner)
    emit_layout(lines, el, inner, multi_line_default=(get_dsl_bool(el, ['multiLine'], False)))

    if el.get('inputHint'):
        emit_mltext(lines, inner, 'InputHint', el['inputHint'])
    if el.get('warningOnEdit') is not None:
        emit_mltext(lines, inner, 'WarningOnEdit', el['warningOnEdit'])
    if el.get('footerText') is not None:
        emit_mltext(lines, inner, 'FooterText', el['footerText'])

    # Формат / формат редактирования (LocalStringType — строка или {ru,en})
    if el.get('format'):
        emit_mltext(lines, inner, 'Format', el['format'])
    if el.get('editFormat'):
        emit_mltext(lines, inner, 'EditFormat', el['editFormat'])

    emit_choice_list(lines, el, inner)

    # Связи по типу / связи параметров выбора / параметры выбора
    emit_type_link(lines, el, inner)
    emit_choice_parameter_links(lines, el, inner)
    emit_choice_parameters(lines, el, inner)

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'InputField')

    lines.append(f'{indent}</InputField>')


def emit_check(lines, el, name, eid, indent):
    lines.append(f'{indent}<CheckBoxField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')
    emit_column_pics(lines, el, inner)
    # CheckBoxType: нет ключа → умный дефолт Auto; "" → подавить; значение → маппинг
    _cbt_map = {'auto': 'Auto', 'checkbox': 'CheckBox', 'switcher': 'Switcher', 'tumbler': 'Tumbler'}
    if 'checkBoxType' in el:
        if el.get('checkBoxType'):
            lines.append(f'{inner}<CheckBoxType>{_cbt_map.get(str(el["checkBoxType"]).lower(), el["checkBoxType"])}</CheckBoxType>')
    else:
        lines.append(f'{inner}<CheckBoxType>Auto</CheckBoxType>')

    emit_title_location(lines, el, inner, 'Right')

    emit_layout(lines, el, inner)

    if el.get('warningOnEdit') is not None:
        emit_mltext(lines, inner, 'WarningOnEdit', el['warningOnEdit'])
    # FooterDataPath / FooterText — общие cell-свойства колонки (как у input/labelField)
    if el.get('footerDataPath'):
        lines.append(f'{inner}<FooterDataPath>{esc_xml_text(str(el["footerDataPath"]))}</FooterDataPath>')
    if el.get('footerText') is not None:
        emit_mltext(lines, inner, 'FooterText', el['footerText'])

    # Формат / формат редактирования (LocalStringType — строка или {ru,en})
    if el.get('format'):
        emit_mltext(lines, inner, 'Format', el['format'])
    if el.get('editFormat'):
        emit_mltext(lines, inner, 'EditFormat', el['editFormat'])

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'CheckBoxField')

    lines.append(f'{indent}</CheckBoxField>')


def emit_radio_button_field(lines, el, name, eid, indent):
    lines.append(f'{indent}<RadioButtonField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')
    emit_title_location(lines, el, inner, 'None')

    rbt = normalize_radio_button_type(el.get('radioButtonType'))
    lines.append(f'{inner}<RadioButtonType>{rbt}</RadioButtonType>')

    if el.get('columnsCount') is not None:
        lines.append(f'{inner}<ColumnsCount>{el["columnsCount"]}</ColumnsCount>')

    emit_choice_list(lines, el, inner)

    emit_layout(lines, el, inner)

    if el.get('warningOnEdit') is not None:
        emit_mltext(lines, inner, 'WarningOnEdit', el['warningOnEdit'])

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    emit_companion_panel(lines, 'ContextMenu', f'{name}КонтекстноеМеню', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'RadioButtonField')

    lines.append(f'{indent}</RadioButtonField>')


# Заголовок декорации (Label/Picture): formatted-aware <Title> через единую ML-text форму
# (reuse resolve_ml_formatted, как у extendedTooltip). Sibling-ключ formatted — back-compat override.


def emit_decoration_title(lines, el, name, indent, auto=False):
    has_key = 'title' in el
    title_val = el['title'] if has_key else (title_from_name(name) if (auto and name) else None)
    if title_val:
        text, fmt = resolve_ml_formatted(title_val)
        if 'formatted' in el:
            fmt = to_dsl_bool(el['formatted'], 'formatted', False)
        lines.append(f'{indent}<Title formatted="{"true" if fmt else "false"}">')
        emit_ml_items(lines, f'{indent}\t', text)
        lines.append(f'{indent}</Title>')
    if el.get('tooltip'):
        emit_mltext(lines, indent, 'ToolTip', el['tooltip'])
    if el.get('tooltipRepresentation'):
        lines.append(f'{indent}<ToolTipRepresentation>{el["tooltipRepresentation"]}</ToolTipRepresentation>')


def emit_label(lines, el, name, eid, indent):
    lines.append(f'{indent}<LabelDecoration name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    # Порядок как у платформы: own-content (флаги/hyperlink/layout/оформление) ПЕРЕД Title
    # (корпус layout-first 16970 vs 44 — заодно убирает шум атрибуции харнесса на многострочном Title).
    emit_common_flags(lines, el, inner)
    if get_dsl_bool(el, ['hyperlink'], False):
        lines.append(f'{inner}<Hyperlink>true</Hyperlink>')
    emit_layout(lines, el, inner)
    emit_appearance(lines, el, inner, 'decoration')

    emit_decoration_title(lines, el, name, inner, auto=True)

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'LabelDecoration')

    lines.append(f'{indent}</LabelDecoration>')


def emit_label_field(lines, el, name, eid, indent):
    lines.append(f'{indent}<LabelField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('titleLocation'):
        lines.append(f'{inner}<TitleLocation>{map_title_loc(el["titleLocation"])}</TitleLocation>')
    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')
    # FooterDataPath — путь данных подвала колонки (общий cell-prop, как у input); после EditMode
    if el.get('footerDataPath'):
        lines.append(f'{inner}<FooterDataPath>{esc_xml_text(str(el["footerDataPath"]))}</FooterDataPath>')
    # PasswordMode на LabelField — платформа эмитит явный false (редко); факт. значение
    if el.get('passwordMode') is not None:
        lines.append(f'{inner}<PasswordMode>{"true" if el["passwordMode"] else "false"}</PasswordMode>')
    emit_column_pics(lines, el, inner)
    # ВНИМАНИЕ: у LabelField платформенный тег <Hiperlink> (опечатка 1С), не <Hyperlink>.
    if get_dsl_bool(el, ['hyperlink'], False):
        lines.append(f'{inner}<Hiperlink>true</Hiperlink>')
    emit_layout(lines, el, inner)

    if el.get('warningOnEdit') is not None:
        emit_mltext(lines, inner, 'WarningOnEdit', el['warningOnEdit'])
    if el.get('footerText') is not None:
        emit_mltext(lines, inner, 'FooterText', el['footerText'])

    # Формат / формат редактирования (LocalStringType — строка или {ru,en})
    if el.get('format'):
        emit_mltext(lines, inner, 'Format', el['format'])
    if el.get('editFormat'):
        emit_mltext(lines, inner, 'EditFormat', el['editFormat'])

    # Оформление (цвета/шрифты/граница + header/footer) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'LabelField')

    lines.append(f'{indent}</LabelField>')


# Блок свойств таблицы, привязанной к динамическому списку (Group A defaults + B/C).


def emit_dynlist_table_block(lines, el, indent):
    # (useAlternationRowColor — общее свойство таблицы, эмитится в emit_table)
    # Group A (гарант. блок): дефолт + override
    ar = 'true' if get_dsl_bool(el, ['autoRefresh'], False) else 'false'
    lines.append(f'{indent}<AutoRefresh>{ar}</AutoRefresh>')
    arp = el['autoRefreshPeriod'] if el.get('autoRefreshPeriod') is not None else 60
    lines.append(f'{indent}<AutoRefreshPeriod>{arp}</AutoRefreshPeriod>')
    lines.append(f'{indent}<Period>')
    lines.append(f'{indent}\t<v8:variant xsi:type="v8:StandardPeriodVariant">Custom</v8:variant>')
    lines.append(f'{indent}\t<v8:startDate>0001-01-01T00:00:00</v8:startDate>')
    lines.append(f'{indent}\t<v8:endDate>0001-01-01T00:00:00</v8:endDate>')
    lines.append(f'{indent}</Period>')
    cfi = el.get('choiceFoldersAndItems') or 'Items'
    lines.append(f'{indent}<ChoiceFoldersAndItems>{cfi}</ChoiceFoldersAndItems>')
    rcr = 'true' if get_dsl_bool(el, ['restoreCurrentRow'], False) else 'false'
    lines.append(f'{indent}<RestoreCurrentRow>{rcr}</RestoreCurrentRow>')
    lines.append(f'{indent}<TopLevelParent xsi:nil="true"/>')
    sr = 'false' if (not get_dsl_bool(el, ['showRoot'], True)) else 'true'
    lines.append(f'{indent}<ShowRoot>{sr}</ShowRoot>')
    arc = 'true' if get_dsl_bool(el, ['allowRootChoice'], False) else 'false'
    lines.append(f'{indent}<AllowRootChoice>{arc}</AllowRootChoice>')
    uodc = el.get('updateOnDataChange') or 'Auto'
    lines.append(f'{indent}<UpdateOnDataChange>{uodc}</UpdateOnDataChange>')
    if el.get('userSettingsGroup'):
        lines.append(f'{indent}<UserSettingsGroup>{el["userSettingsGroup"]}</UserSettingsGroup>')
    agcru = 'false' if (not get_dsl_bool(el, ['allowGettingCurrentRowURL'], True)) else 'true'
    lines.append(f'{indent}<AllowGettingCurrentRowURL>{agcru}</AllowGettingCurrentRowURL>')


def emit_table(lines, el, name, eid, indent):
    _current_table_name['name'] = name   # дефолт source для кастомных дополнений в commandBar
    lines.append(f'{indent}<Table name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('representation'):
        lines.append(f'{inner}<Representation>{el["representation"]}</Representation>')
    if el.get('titleLocation'):
        lines.append(f'{inner}<TitleLocation>{map_title_loc(el["titleLocation"])}</TitleLocation>')
    # ChangeRowSet/Order — явное значение (в т.ч. false: платформа пишет его на ValueTable)
    if 'changeRowSet' in el and el['changeRowSet'] is not None:
        lines.append(f'{inner}<ChangeRowSet>{"true" if get_dsl_bool(el, ["changeRowSet"], False) else "false"}</ChangeRowSet>')
    if 'changeRowOrder' in el and el['changeRowOrder'] is not None:
        lines.append(f'{inner}<ChangeRowOrder>{"true" if get_dsl_bool(el, ["changeRowOrder"], False) else "false"}</ChangeRowOrder>')
    if get_dsl_bool(el, ['autoInsertNewRow'], False):
        lines.append(f'{inner}<AutoInsertNewRow>true</AutoInsertNewRow>')
    # RowFilter — nil-плейсхолдер (ключ присутствует → эмитим)
    if 'rowFilter' in el:
        lines.append(f'{inner}<RowFilter xsi:nil="true"/>')
    # Высота в строках (<HeightInTableRows>) — отдельное свойство от <Height> (высота элемента,
    # эмитится generic-ом emit_layout ниже). Таблица может нести оба (237 в корпусе).
    if el.get('heightInTableRows'):
        lines.append(f'{inner}<HeightInTableRows>{el["heightInTableRows"]}</HeightInTableRows>')
    if (not get_dsl_bool(el, ['header'], True)):
        lines.append(f'{inner}<Header>false</Header>')
    if get_dsl_bool(el, ['footer'], False):
        lines.append(f'{inner}<Footer>true</Footer>')

    if el.get('commandBarLocation'):
        lines.append(f'{inner}<CommandBarLocation>{el["commandBarLocation"]}</CommandBarLocation>')
    if el.get('searchStringLocation'):
        lines.append(f'{inner}<SearchStringLocation>{el["searchStringLocation"]}</SearchStringLocation>')

    if get_dsl_bool(el, ['choiceMode'], False):
        lines.append(f'{inner}<ChoiceMode>true</ChoiceMode>')
    # Скаляры таблицы (захват «как есть»). Autofill — СВОЁ свойство таблицы (≠ AutoCommandBar autofill = tableAutofill).
    if el.get('autofill') is not None:
        lines.append(f'{inner}<Autofill>{"true" if el["autofill"] else "false"}</Autofill>')
    if get_dsl_bool(el, ['multipleChoice'], False):
        lines.append(f'{inner}<MultipleChoice>true</MultipleChoice>')
    if el.get('searchOnInput'):
        lines.append(f'{inner}<SearchOnInput>{el["searchOnInput"]}</SearchOnInput>')
    if el.get('markIncomplete') is not None:
        lines.append(f'{inner}<AutoMarkIncomplete>{"true" if el["markIncomplete"] else "false"}</AutoMarkIncomplete>')
    # Высота шапки/подвала в строках (pass-through; 1С толерантна к порядку детей Table)
    if el.get('headerHeight') is not None:
        lines.append(f'{inner}<HeaderHeight>{el["headerHeight"]}</HeaderHeight>')
    if el.get('footerHeight') is not None:
        lines.append(f'{inner}<FooterHeight>{el["footerHeight"]}</FooterHeight>')
    if get_dsl_bool(el, ['useAlternationRowColor'], False):
        lines.append(f'{inner}<UseAlternationRowColor>true</UseAlternationRowColor>')
    if el.get('selectionMode'):
        lines.append(f'{inner}<SelectionMode>{el["selectionMode"]}</SelectionMode>')
    if el.get('rowSelectionMode'):
        lines.append(f'{inner}<RowSelectionMode>{el["rowSelectionMode"]}</RowSelectionMode>')
    if (not get_dsl_bool(el, ['verticalLines'], True)):
        lines.append(f'{inner}<VerticalLines>false</VerticalLines>')
    if (not get_dsl_bool(el, ['horizontalLines'], True)):
        lines.append(f'{inner}<HorizontalLines>false</HorizontalLines>')
    if el.get('initialTreeView'):
        lines.append(f'{inner}<InitialTreeView>{el["initialTreeView"]}</InitialTreeView>')
    if el.get('enableDrag') is not None:
        lines.append(f'{inner}<EnableDrag>{"true" if el["enableDrag"] else "false"}</EnableDrag>')
    if el.get('rowPictureDataPath'):
        lines.append(f'{inner}<RowPictureDataPath>{el["rowPictureDataPath"]}</RowPictureDataPath>')
    # RowsPicture — та же конвенция, что ValuesPicture (дефолт LoadTransparent=false; abs/TransparentPixel)
    emit_picture_ref(lines, el.get('rowsPicture'), 'RowsPicture', inner)
    # Использование текущей строки таблицы (pass-through; в корпусе соседствует с блоком дин-списка)
    if el.get('currentRowUse'):
        lines.append(f'{inner}<CurrentRowUse>{el["currentRowUse"]}</CurrentRowUse>')
    # Запрос обновления дин-списка (pass-through; в корпусе всегда PullFromTop)
    if el.get('refreshRequest'):
        lines.append(f'{inner}<RefreshRequest>{el["refreshRequest"]}</RefreshRequest>')
    # Блок свойств дин-список-таблицы (помечена эвристикой)
    if el.get('_dynList'):
        emit_dynlist_table_block(lines, el, inner)
    if el.get('viewStatusLocation'):
        lines.append(f'{inner}<ViewStatusLocation>{el["viewStatusLocation"]}</ViewStatusLocation>')
    if el.get('searchControlLocation'):
        lines.append(f'{inner}<SearchControlLocation>{el["searchControlLocation"]}</SearchControlLocation>')
    emit_layout(lines, el, inner)

    # CommandSet таблицы эмитится через emit_layout (общий механизм поля)

    # Оформление (цвета/граница таблицы) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    # AutoCommandBar — with optional Autofill control
    if el.get('commandBar') is not None:
        emit_companion_panel(lines, 'AutoCommandBar', f'{name}\u041a\u043e\u043c\u0430\u043d\u0434\u043d\u0430\u044f\u041f\u0430\u043d\u0435\u043b\u044c', inner, el.get('commandBar'))
    elif el.get('tableAutofill') is not None:
        acb_id = new_id()
        acb_name = f'{name}\u041a\u043e\u043c\u0430\u043d\u0434\u043d\u0430\u044f\u041f\u0430\u043d\u0435\u043b\u044c'
        af_val = 'true' if el['tableAutofill'] else 'false'
        lines.append(f'{inner}<AutoCommandBar name="{acb_name}" id="{acb_id}">')
        lines.append(f'{inner}\t<Autofill>{af_val}</Autofill>')
        lines.append(f'{inner}</AutoCommandBar>')
    else:
        emit_companion(lines, 'AutoCommandBar', f'{name}\u041a\u043e\u043c\u0430\u043d\u0434\u043d\u0430\u044f\u041f\u0430\u043d\u0435\u043b\u044c', inner)
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))
    adds = el.get('additions')
    emit_table_addition(lines, 'searchString',  name, inner, get_addition_override(adds, 'searchString'))
    emit_table_addition(lines, 'viewStatus',    name, inner, get_addition_override(adds, 'viewStatus'))
    emit_table_addition(lines, 'searchControl', name, inner, get_addition_override(adds, 'searchControl'))

    # Columns
    if el.get('columns') and len(el['columns']) > 0:
        lines.append(f'{inner}<ChildItems>')
        prev_table = _handler_table['name']
        _handler_table['name'] = name
        for col in el['columns']:
            emit_element(lines, col, f'{inner}\t')
        _handler_table['name'] = prev_table
        lines.append(f'{inner}</ChildItems>')

    emit_events(lines, el, name, inner, 'Table', get_table_source(el))

    lines.append(f'{indent}</Table>')


def emit_pages(lines, el, name, eid, indent):
    lines.append(f'{indent}<Pages name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    emit_title(lines, el, name, inner)

    if el.get('pagesRepresentation'):
        lines.append(f'{inner}<PagesRepresentation>{el["pagesRepresentation"]}</PagesRepresentation>')
    # \u0418\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u043d\u0438\u0435 \u0442\u0435\u043a\u0443\u0449\u0435\u0439 \u0441\u0442\u0440\u043e\u043a\u0438 (\u043f\u043e\u0441\u043b\u0435 PagesRepresentation, \u043f\u043e\u0440\u044f\u0434\u043e\u043a XSD)
    if el.get('currentRowUse'):
        lines.append(f'{inner}<CurrentRowUse>{el["currentRowUse"]}</CurrentRowUse>')

    emit_common_flags(lines, el, inner)
    emit_layout(lines, el, inner)

    # \u041e\u0444\u043e\u0440\u043c\u043b\u0435\u043d\u0438\u0435 (\u0446\u0432\u0435\u0442\u0430/\u0448\u0440\u0438\u0444\u0442\u044b/\u0433\u0440\u0430\u043d\u0438\u0446\u0430) \u0437\u0430\u0433\u043e\u043b\u043e\u0432\u043a\u0430 \u0433\u0440\u0443\u043f\u043f\u044b \u0441\u0442\u0440\u0430\u043d\u0438\u0446 \u2014 TitleFont/TitleTextColor/\u2026 (\u043a\u0430\u043a \u0443 Page)
    emit_appearance(lines, el, inner, 'field')

    # Companion
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'Pages')

    # Children (pages)
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t')
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</Pages>')


def emit_page(lines, el, name, eid, indent):
    lines.append(f'{indent}<Page name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    warn_events_ignored(el, 'Page', name)

    emit_title(lines, el, name, inner, auto=True)
    emit_common_flags(lines, el, inner)

    # Картинка страницы (иконка вкладки): после Title/флагов, перед Group (порядок XSD).
    # Конвенция как у ValuesPicture (дефолт LoadTransparent=false): скаляр-Ref/'abs:X' или объект.
    emit_picture_ref(lines, el.get('picture'), 'Picture', inner)

    if el.get('group'):
        orientation_map = {
            'horizontal': 'Horizontal',
            'vertical': 'Vertical',
            'alwayshorizontal': 'AlwaysHorizontal',
            'alwaysvertical': 'Vertical',  # старое написание; у страницы такого значения нет
            'horizontalifpossible': 'HorizontalIfPossible',
        }
        orientation = orientation_map.get(str(el['group']).lower())
        if orientation:
            lines.append(f'{inner}<Group>{orientation}</Group>')
        else:
            _warn_unrecognized('page group orientation', el['group'], ('vertical', 'horizontalIfPossible', 'alwaysHorizontal'), name)
    # ShowTitle=true — умолчание платформы (в корпусе только false): пишем лишь false
    if el.get('showTitle') is not None and not el['showTitle']:
        lines.append(f'{inner}<ShowTitle>false</ShowTitle>')
    # Формат значения пути к данным заголовка (<Format>; парный к titleDataPath страницы)
    if el.get('format'):
        emit_mltext(lines, inner, 'Format', el['format'])
    if el.get('editFormat'):
        emit_mltext(lines, inner, 'EditFormat', el['editFormat'])
    emit_layout(lines, el, inner)

    # \u041e\u0444\u043e\u0440\u043c\u043b\u0435\u043d\u0438\u0435 \u0441\u0442\u0440\u0430\u043d\u0438\u0446\u044b (BackColor / TitleTextColor / TitleFont) \u2014 \u043f\u043e\u0441\u043b\u0435 ShowTitle, \u043f\u0435\u0440\u0435\u0434 \u043a\u043e\u043c\u043f\u0430\u043d\u044c\u043e\u043d\u043e\u043c
    emit_appearance(lines, el, inner, 'field')

    # Companion
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    # Children
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t')
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</Page>')


def emit_button(lines, el, name, eid, indent, in_cmd_bar=False):
    lines.append(f'{indent}<Button name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    # (общие свойства — через emit_layout ниже; отдельный вызов был бы двойной эмиссией)

    # Type — context-aware. Inside command bars (cmdBar/autoCmdBar/popup) only
    # CommandBarButton/CommandBarHyperlink are valid; UsualButton/Hyperlink would be ignored.
    # Forgiving resolver: any "ordinary button" hint resolves to UsualButton/CommandBarButton,
    # any "hyperlink" hint resolves to Hyperlink/CommandBarHyperlink — depending on context.
    btn_type = None
    if el.get('type'):
        raw = str(el['type'])
        if in_cmd_bar:
            cmd_bar_map = {
                'usual': 'CommandBarButton',
                'UsualButton': 'CommandBarButton',
                'commandBar': 'CommandBarButton',
                'CommandBarButton': 'CommandBarButton',
                'hyperlink': 'CommandBarHyperlink',
                'Hyperlink': 'CommandBarHyperlink',
                'CommandBarHyperlink': 'CommandBarHyperlink',
            }
            btn_type = cmd_bar_map.get(raw, raw)
        else:
            normal_map = {
                'usual': 'UsualButton',
                'UsualButton': 'UsualButton',
                'commandBar': 'UsualButton',
                'CommandBarButton': 'UsualButton',
                'hyperlink': 'Hyperlink',
                'Hyperlink': 'Hyperlink',
                'CommandBarHyperlink': 'Hyperlink',
            }
            btn_type = normal_map.get(raw, raw)
    elif in_cmd_bar:
        btn_type = 'CommandBarButton'
    if btn_type:
        lines.append(f'{inner}<Type>{btn_type}</Type>')

    # CommandName
    if el.get('command'):
        lines.append(f'{inner}<CommandName>Form.Command.{el["command"]}</CommandName>')
    # commandName — глобальная команда «как есть» (CommonCommand.X, Catalog.X.Command.Y …), без обёртки Form.
    if el.get('commandName') and not el.get('command'):
        lines.append(f'{inner}<CommandName>{el["commandName"]}</CommandName>')
    if el.get('stdCommand'):
        sc = str(el['stdCommand'])
        m = re.match(r'^(.+)\.(.+)$', sc)
        if m:
            lines.append(f'{inner}<CommandName>Form.Item.{m.group(1)}.StandardCommand.{m.group(2)}</CommandName>')
        else:
            lines.append(f'{inner}<CommandName>Form.StandardCommand.{sc}</CommandName>')
    # Parameter команды (после CommandName): строка → xr:MDObjectRef (объект метаданных);
    # объект {type} → v8:TypeDescription (грамматика типа). Forgiving-синоним 'параметр'.
    btn_param = el.get('parameter')
    if btn_param is None:
        btn_param = el.get('параметр')
    if btn_param is not None:
        if isinstance(btn_param, dict) and btn_param.get('type'):
            emit_type(lines, str(btn_param['type']), inner, tag='Parameter', tag_attrs=' xsi:type="v8:TypeDescription"')
        else:
            lines.append(f'{inner}<Parameter xsi:type="xr:MDObjectRef">{esc_xml_text(str(btn_param))}</Parameter>')
    # DataPath — привязка команды кнопки к контексту (Объект.Ref, Items.X.CurrentData.Поле)
    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not (el.get('command') or el.get('commandName') or el.get('stdCommand')))
    emit_common_flags(lines, el, inner)

    if get_dsl_bool(el, ['defaultButton'], False):
        lines.append(f'{inner}<DefaultButton>true</DefaultButton>')
    # Check (пометка toggle-кнопки командной панели) — платформа эмитит только true.
    # Ключ 'checked' (не 'check': 'check' — тип-ключ CheckBoxField, был бы конфликт диспетчера типов)
    if get_dsl_bool(el, ['checked'], False):
        lines.append(f'{inner}<Check>true</Check>')

    # Picture
    emit_command_picture(lines, el.get('picture'), el.get('loadTransparent'), inner)

    if el.get('representation'):
        lines.append(f'{inner}<Representation>{el["representation"]}</Representation>')

    if el.get('locationInCommandBar'):
        lines.append(f'{inner}<LocationInCommandBar>{el["locationInCommandBar"]}</LocationInCommandBar>')
    emit_layout(lines, el, inner)

    # Оформление (цвета/шрифт/граница) — перед компаньоном (профиль кнопки)
    emit_appearance(lines, el, inner, 'button')

    # Companion
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'Button')

    lines.append(f'{indent}</Button>')


def emit_picture_decoration(lines, el, name, eid, indent):
    lines.append(f'{indent}<PictureDecoration name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    emit_decoration_title(lines, el, name, inner)
    # Текст при невыбранной картинке (NonselectedPictureText) — после Title (порядок корпуса)
    if el.get('nonselectedPictureText') is not None:
        emit_mltext(lines, inner, 'NonselectedPictureText', el['nonselectedPictureText'])
    emit_common_flags(lines, el, inner)

    # Источник картинки — ТОЛЬКО src (ключ 'picture' = тип/имя элемента, не источник).
    # Префикс "abs:" → встроенная картинка <xr:Abs>; иначе именованная/стилевая <xr:Ref>.
    if el.get('src'):
        src_str = str(el['src'])
        lt = 'true' if get_dsl_bool(el, ['loadTransparent'], False) else 'false'
        lines.append(f'{inner}<Picture>')
        if src_str.startswith('abs:'):
            lines.append(f'{inner}\t<xr:Abs>{esc_xml_text(src_str[4:])}</xr:Abs>')
        else:
            lines.append(f'{inner}\t<xr:Ref>{esc_xml_text(src_str)}</xr:Ref>')
        lines.append(f'{inner}\t<xr:LoadTransparent>{lt}</xr:LoadTransparent>')
        tpx = el.get('transparentPixel')
        if tpx:
            lines.append(f'{inner}\t<xr:TransparentPixel x="{tpx.get("x")}" y="{tpx.get("y")}"/>')
        lines.append(f'{inner}</Picture>')

    if get_dsl_bool(el, ['hyperlink'], False):
        lines.append(f'{inner}<Hyperlink>true</Hyperlink>')
    emit_layout(lines, el, inner)
    # EnableDrag — фактическое значение (декорация-картинка перетаскиваема; декомпилятор ловит generic-ом)
    if el.get('enableDrag') is not None:
        lines.append(f'{inner}<EnableDrag>{"true" if el["enableDrag"] else "false"}</EnableDrag>')

    # Оформление (цвета/шрифт/граница) — профиль декорации (1С толерантна к порядку appearance)
    emit_appearance(lines, el, inner, 'decoration')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'PictureDecoration')

    lines.append(f'{indent}</PictureDecoration>')


def emit_picture_field(lines, el, name, eid, indent):
    lines.append(f'{indent}<PictureField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner)
    emit_common_flags(lines, el, inner)

    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')
    emit_column_pics(lines, el, inner)
    if el.get('titleLocation'):
        lines.append(f'{inner}<TitleLocation>{map_title_loc(el["titleLocation"])}</TitleLocation>')
    if get_dsl_bool(el, ['hyperlink'], False):
        lines.append(f'{inner}<Hyperlink>true</Hyperlink>')

    emit_layout(lines, el, inner)
    # EnableDrag — фактическое значение (поле картинки перетаскиваемо; декомпилятор ловит generic-ом)
    if el.get('enableDrag') is not None:
        lines.append(f'{inner}<EnableDrag>{"true" if el["enableDrag"] else "false"}</EnableDrag>')

    # FooterDataPath / FooterText — общие cell-свойства колонки (как у input/labelField)
    if el.get('footerDataPath'):
        lines.append(f'{inner}<FooterDataPath>{esc_xml_text(str(el["footerDataPath"]))}</FooterDataPath>')
    if el.get('footerText') is not None:
        emit_mltext(lines, inner, 'FooterText', el['footerText'])

    # ValuesPicture — picture (collection) used to render the field's value.
    # Required for a Boolean-bound PictureField to actually show an icon.
    # Скаляр (Ref) или объект {src, loadTransparent}; LoadTransparent эмитится всегда.
    emit_picture_ref(lines, el.get('valuesPicture'), 'ValuesPicture', inner)
    if el.get('nonselectedPictureText') is not None:
        emit_mltext(lines, inner, 'NonselectedPictureText', el['nonselectedPictureText'])

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'PictureField')

    lines.append(f'{indent}</PictureField>')


def emit_simple_field(lines, el, name, eid, indent, xml_tag, type_key):
    # Спец-поля "документ/датчик" (SpreadSheet/HTML/Text/Formatted/ProgressBar/TrackBar):
    # единый скелет поля. Типоспец. enum/bool скаляры — через generic (emit_layout);
    # числовые скаляры датчиков (min/max/шаги) — без xsi:type; enableDrag — фактическое значение.
    lines.append(f'{indent}<{xml_tag} name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')
    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)
    if el.get('titleLocation'):
        lines.append(f'{inner}<TitleLocation>{map_title_loc(el["titleLocation"])}</TitleLocation>')
    if el.get('editMode'):
        lines.append(f'{inner}<EditMode>{el["editMode"]}</EditMode>')

    emit_layout(lines, el, inner)

    # EnableDrag — фактическое значение (SpreadSheet; платформа эмитит явный false). enableStartDrag — через emit_layout.
    if el.get('enableDrag') is not None:
        lines.append(f'{inner}<EnableDrag>{"true" if el["enableDrag"] else "false"}</EnableDrag>')

    # Датчики (ProgressBar/TrackBar) — числовые скаляры (без xsi:type)
    for key, tag in (('minValue', 'MinValue'), ('maxValue', 'MaxValue'), ('largeStep', 'LargeStep'), ('markingStep', 'MarkingStep'), ('step', 'Step')):
        if el.get(key) is not None:
            lines.append(f'{inner}<{tag}>{el[key]}</{tag}>')

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}КонтекстноеМеню', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, xml_tag)

    lines.append(f'{indent}</{xml_tag}>')


def emit_gantt_chart(lines, el, name, eid, indent):
    # GanttChartField — скелет поля + вложенная <Table> (полноценная таблица, через emit_element).
    lines.append(f'{indent}<GanttChartField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')
    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)
    if el.get('titleLocation'):
        lines.append(f'{inner}<TitleLocation>{map_title_loc(el["titleLocation"])}</TitleLocation>')
    emit_layout(lines, el, inner)
    emit_appearance(lines, el, inner, 'field')
    emit_companion_panel(lines, 'ContextMenu', f'{name}КонтекстноеМеню', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))
    # Вложенная таблица диаграммы Ганта (стандартный Table — переиспользуем emit_element)
    if el.get('ganttTable'):
        emit_element(lines, el['ganttTable'], inner)
    emit_events(lines, el, name, inner, 'GanttChartField')
    lines.append(f'{indent}</GanttChartField>')


def emit_calendar(lines, el, name, eid, indent):
    lines.append(f'{indent}<CalendarField name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'

    if el.get('path'):
        lines.append(f'{inner}<DataPath>{el["path"]}</DataPath>')

    emit_title(lines, el, name, inner, auto=not el.get('path'))
    emit_common_flags(lines, el, inner)

    if el.get('titleLocation'):
        loc = map_title_loc(el['titleLocation'])
        lines.append(f'{inner}<TitleLocation>{loc}</TitleLocation>')

    emit_layout(lines, el, inner)

    # Календарно-специфичные свойства (порядок схемы: после layout, до companions)
    if el.get('selectionMode'):
        lines.append(f'{inner}<SelectionMode>{el["selectionMode"]}</SelectionMode>')
    if el.get('showCurrentDate') is not None:
        lines.append(f'{inner}<ShowCurrentDate>{"true" if el["showCurrentDate"] else "false"}</ShowCurrentDate>')
    if el.get('widthInMonths') is not None:
        lines.append(f'{inner}<WidthInMonths>{el["widthInMonths"]}</WidthInMonths>')
    if el.get('heightInMonths') is not None:
        lines.append(f'{inner}<HeightInMonths>{el["heightInMonths"]}</HeightInMonths>')
    if el.get('showMonthsPanel') is not None:
        lines.append(f'{inner}<ShowMonthsPanel>{"true" if el["showMonthsPanel"] else "false"}</ShowMonthsPanel>')

    # Оформление (цвета/шрифты/граница) — перед компаньонами
    emit_appearance(lines, el, inner, 'field')

    # Companions
    emit_companion_panel(lines, 'ContextMenu', f'{name}\u041a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u043d\u043e\u0435\u041c\u0435\u043d\u044e', inner, el.get('contextMenu'))
    emit_companion(lines, 'ExtendedTooltip', f'{name}\u0420\u0430\u0441\u0448\u0438\u0440\u0435\u043d\u043d\u0430\u044f\u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430', inner, el.get('extendedTooltip'))

    emit_events(lines, el, name, inner, 'CalendarField')

    lines.append(f'{indent}</CalendarField>')


def emit_command_bar(lines, el, name, eid, indent):
    lines.append(f'{indent}<CommandBar name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    warn_events_ignored(el, 'CommandBar', name)

    emit_title(lines, el, name, inner)

    if el.get('commandSource'):
        lines.append(f'{inner}<CommandSource>{el["commandSource"]}</CommandSource>')

    if get_dsl_bool(el, ['autofill'], False):
        lines.append(f'{inner}<Autofill>true</Autofill>')

    # CommandBar хранит HorizontalLocation фактически (включая Auto); ≠ дополнениям (Auto=скип)
    if el.get('horizontalLocation'):
        _hlv = {'auto': 'Auto', 'left': 'Left', 'right': 'Right', 'center': 'Center'}.get(str(el['horizontalLocation']).lower(), str(el['horizontalLocation']))
        lines.append(f'{inner}<HorizontalLocation>{_hlv}</HorizontalLocation>')

    emit_common_flags(lines, el, inner)
    emit_layout(lines, el, inner)
    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    # Children
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t', in_cmd_bar=True)
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</CommandBar>')


def emit_popup(lines, el, name, eid, indent):
    lines.append(f'{indent}<Popup name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    warn_events_ignored(el, 'Popup', name)

    emit_title(lines, el, name, inner, auto=True)
    emit_common_flags(lines, el, inner)

    # Источник команд попапа (после Title/ToolTip, перед компаньоном) — как у ButtonGroup/CommandBar
    if el.get('commandSource'):
        lines.append(f'{inner}<CommandSource>{el["commandSource"]}</CommandSource>')

    emit_command_picture(lines, el.get('picture'), el.get('loadTransparent'), inner)

    if el.get('representation'):
        lines.append(f'{inner}<Representation>{el["representation"]}</Representation>')
    emit_layout(lines, el, inner)

    # Оформление попапа (TitleTextColor / TitleFont) — перед компаньоном
    emit_appearance(lines, el, inner, 'field')

    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    # Children
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t', in_cmd_bar=True)
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</Popup>')


def emit_button_group(lines, el, name, eid, indent):
    lines.append(f'{indent}<ButtonGroup name="{name}" id="{eid}"{di_attr(el)}>')
    inner = f'{indent}\t'
    warn_events_ignored(el, 'ButtonGroup', name)

    emit_title(lines, el, name, inner)

    if el.get('commandSource'):
        lines.append(f'{inner}<CommandSource>{el["commandSource"]}</CommandSource>')

    if el.get('representation'):
        lines.append(f'{inner}<Representation>{el["representation"]}</Representation>')

    emit_common_flags(lines, el, inner)
    emit_layout(lines, el, inner)

    # Companion: ExtendedTooltip
    emit_companion(lines, 'ExtendedTooltip', f'{name}РасширеннаяПодсказка', inner, el.get('extendedTooltip'))

    # Children (кнопки в контексте командной панели)
    if el.get('children') and len(el['children']) > 0:
        lines.append(f'{inner}<ChildItems>')
        for child in el['children']:
            emit_element(lines, child, f'{inner}\t', in_cmd_bar=True)
        lines.append(f'{inner}</ChildItems>')

    lines.append(f'{indent}</ButtonGroup>')


# --- Attribute emitter ---


def emit_functional_options(lines, fo, indent):
    # <FunctionalOptions><Item>FunctionalOption.X</Item>…> — у Attribute/Command/Column.
    # Forgiving: "X"/"FunctionalOption.X" → FunctionalOption.X; GUID (расширение) — как есть.
    if not fo:
        return
    lines.append(f'{indent}<FunctionalOptions>')
    for opt in fo:
        v = str(opt)
        if re.match(r'^[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}$', v):
            pass
        elif v.startswith('FunctionalOption.'):
            pass
        else:
            v = f'FunctionalOption.{v}'
        lines.append(f'{indent}\t<Item>{v}</Item>')
    lines.append(f'{indent}</FunctionalOptions>')


def emit_attr_column(lines, col, indent):
    # Колонка реквизита (ValueTable/Tree или AdditionalColumns): name/Title/Type/FunctionalOptions.
    col_id = new_id()
    lines.append(f'{indent}<Column name="{col["name"]}" id="{col_id}">')
    if col.get('title'):
        emit_mltext(lines, f'{indent}\t', 'Title', col['title'])
    emit_type(lines, str(col.get('type', '')), f'{indent}\t')
    # Проверка заполнения колонки → <FillCheck> (как у реквизита; bool true→ShowError / строка verbatim)
    cfc = col.get('fillCheck') if col.get('fillCheck') is not None else col.get('fillChecking')
    if cfc is not None:
        cfcv = ('ShowError' if cfc else None) if isinstance(cfc, bool) else str(cfc)
        if cfcv:
            lines.append(f'{indent}\t<FillCheck>{cfcv}</FillCheck>')
    emit_functional_options(lines, col.get('functionalOptions'), f'{indent}\t')
    # Ролевой доступ колонки (View/Edit) — xr-флаг, как у самого реквизита
    if col.get('view') is not None:
        emit_xr_flag(lines, 'View', col['view'], f'{indent}\t')
    if col.get('edit') is not None:
        emit_xr_flag(lines, 'Edit', col['edit'], f'{indent}\t')
    lines.append(f'{indent}</Column>')


# --- Schema-параметры динамического списка (DataCompositionSchemaParameter) ---
# Зеркало form-compile.ps1 (Emit-DLParameters). Та же сущность, что параметры СКД, но в
# форме: обёртка <Parameter> + дети dcssch:. DSL переиспользует грамматику параметров СКД.
# Контекстные дефолты: useRestriction эмитим ВСЕГДА, дефолт true (в СКД false); title — авто
# из имени; пустое value — всегда xsi:nil (даже при известном типе). Канон. порядок детей
# (по корпусу): name, title, valueType, value, useRestriction, expression, availableValue*,
# valueListAllowed, availableAsField, inputParameters, denyIncompleteValues, use.


def emit_dl_mltext(lines, indent, tag, text):
    # ML-текст с xsi:type="v8:LocalStringType" (в dcssch:* обязателен; emit_mltext его не ставит).
    lines.append(f'{indent}<{tag} xsi:type="v8:LocalStringType">')
    emit_ml_items(lines, f'{indent}\t', text)
    lines.append(f'{indent}</{tag}>')


def split_dl_valuelist_csv(s):
    result = []
    if s is None:
        return result
    items = []
    buf = []
    in_quote = None
    for ch in s:
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
        elif ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
        elif ch == ',':
            items.append(''.join(buf)); buf = []
        else:
            buf.append(ch)
    if buf:
        items.append(''.join(buf))
    for raw in items:
        t = raw.strip()
        if len(t) >= 2 and ((t[0] == "'" and t[-1] == "'") or (t[0] == '"' and t[-1] == '"')):
            t = t[1:-1]
        if t != '':
            result.append(t)
    return result


def parse_dl_param_shorthand(s):
    result = {'name': '', 'type': '', 'value': None, 'title': None}
    if '@valueList' in s:
        result['valueListAllowed'] = True
        s = re.sub(r'\s*@valueList', '', s)
    if '@hidden' in s:
        result['hidden'] = True
        s = re.sub(r'\s*@hidden', '', s)
    m = re.search(r'\[([^\]]*)\]', s)
    if m:
        result['title'] = m.group(1).strip()
        s = re.sub(r'\s*\[[^\]]*\]\s*', ' ', s).strip()
    # Тип может быть СОСТАВНЫМ (A | B | C — с пробелами); значение — после '=' (тип '=' не содержит).
    m = re.match(r'^([^:]+):\s*([^=]+?)(\s*=\s*(.*))?$', s)
    if m:
        result['name'] = m.group(1).strip()
        type_raw = m.group(2).strip()
        if re.search(r'[|+]', type_raw):
            result['type'] = ' | '.join(resolve_type_str(p.strip()) for p in re.split(r'\s*[|+]\s*', type_raw))
        else:
            result['type'] = resolve_type_str(type_raw)
        if m.group(4):
            rhs = m.group(4).strip()
            items = split_dl_valuelist_csv(rhs)
            if len(items) >= 2:
                result['value'] = items
                result['valueListAllowed'] = True
            elif len(items) == 1:
                result['value'] = items[0]
            else:
                result['value'] = rhs
    else:
        result['name'] = s.strip()
    return result


def is_dl_empty_value(v):
    if v is None:
        return True
    sv = str(v).strip()
    return sv == '' or sv == '_' or sv.lower() == 'null'


# Вид значения для ветвлений эмиттеров значений (параметры, пустые значения): примитив любого
# написания (Число(15,2), numeric, String(10)) → decimal / string / date / dateTime / time, прочее —
# через синонимы навыка. Квалификаторы значению не нужны и отбрасываются.
def get_value_kind_type(type_str):
    if not type_str:
        return type_str
    prim = parse_primitive_type(type_str, 0, 0, 0)
    if prim and not prim.get('error'):
        if prim['kind'] == 'Number':
            return 'decimal'
        if prim['kind'] == 'String':
            return 'string'
        if prim['fractions'] == 'Date':
            return 'date'
        if prim['fractions'] == 'Time':
            return 'time'
        return 'dateTime'
    return resolve_type_str(type_str)


def emit_dl_value(lines, type_str, val, indent, value_list_allowed=False):
    type_str = get_value_kind_type(type_str)
    if is_dl_empty_value(val):
        # Дин-список: пустое значение платформа ВСЕГДА пишет как xsi:nil (даже при известном типе).
        if value_list_allowed:
            return
        lines.append(f'{indent}<dcssch:value xsi:nil="true"/>')
        return
    if isinstance(val, bool):
        val_str = 'true' if val else 'false'
    else:
        val_str = str(val)
    t = type_str or ''
    if re.match(r'^(date|dateTime|time)', t):
        lines.append(f'{indent}<dcssch:value xsi:type="xs:dateTime">{esc_xml_text(val_str)}</dcssch:value>')
    elif t == 'boolean':
        lines.append(f'{indent}<dcssch:value xsi:type="xs:boolean">{esc_xml_text(val_str)}</dcssch:value>')
    elif t == 'v8:Type':
        ns_attr = _value_type_ns_attr('v8:Type', val_str)
        lines.append(f'{indent}<dcssch:value{ns_attr} xsi:type="v8:Type">{esc_xml_text(val_str)}</dcssch:value>')
    elif re.match(r'^ent:', t):
        # системное перечисление (ent:X) — value несёт тот же xsi:type
        lines.append(f'{indent}<dcssch:value xsi:type="{t}">{esc_xml_text(val_str)}</dcssch:value>')
    elif re.match(r'^decimal', t):
        lines.append(f'{indent}<dcssch:value xsi:type="xs:decimal">{esc_xml_text(val_str)}</dcssch:value>')
    elif re.match(r'^string', t):
        lines.append(f'{indent}<dcssch:value xsi:type="xs:string">{esc_xml_text(val_str)}</dcssch:value>')
    elif re.match(r'^(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef|ChartOfCharacteristicTypesRef|ChartOfCalculationTypesRef|BusinessProcessRef|TaskRef|ExchangePlanRef)\.', t):
        lines.append(f'{indent}<dcssch:value xsi:type="dcscor:DesignTimeValue">{esc_xml_text(normalize_design_time_value(val_str))}</dcssch:value>')
    else:
        if re.match(r'^\d{4}-\d{2}-\d{2}T', val_str):
            lines.append(f'{indent}<dcssch:value xsi:type="xs:dateTime">{esc_xml_text(val_str)}</dcssch:value>')
        elif val_str in ('true', 'false'):
            lines.append(f'{indent}<dcssch:value xsi:type="xs:boolean">{esc_xml_text(val_str)}</dcssch:value>')
        elif re.match(r'^(ПланСчетов|Справочник|Перечисление|Документ|ПланВидовХарактеристик|ПланВидовРасчета|БизнесПроцесс|Задача|РегистрСведений|ПланОбмена)\.', val_str) or re.match(r'^(ChartOfAccounts|Catalog|Enum|Document|ChartOfCharacteristicTypes|ChartOfCalculationTypes|BusinessProcess|Task|InformationRegister|ExchangePlan)\.', val_str):
            lines.append(f'{indent}<dcssch:value xsi:type="dcscor:DesignTimeValue">{esc_xml_text(normalize_design_time_value(val_str))}</dcssch:value>')
        else:
            lines.append(f'{indent}<dcssch:value xsi:type="xs:string">{esc_xml_text(val_str)}</dcssch:value>')


def emit_dl_value_type(lines, type_str, indent):
    if not type_str:
        return
    lines.append(f'{indent}<dcssch:valueType>')
    for part in re.split(r'\s*[|+]\s*', str(type_str)):
        emit_single_type(lines, part.strip(), f'{indent}\t')
    lines.append(f'{indent}</dcssch:valueType>')


def emit_dl_available_value(lines, av, type_str, indent):
    lines.append(f'{indent}<dcssch:availableValue>')
    av_val = av.get('value') if isinstance(av, dict) else None
    emit_dl_value(lines, type_str, av_val, f'{indent}\t', False)
    pres = (av.get('presentation') or av.get('title')) if isinstance(av, dict) else None
    if pres:
        emit_dl_mltext(lines, f'{indent}\t', 'dcssch:presentation', pres)
    lines.append(f'{indent}</dcssch:availableValue>')


def emit_dl_input_parameters(lines, ip, indent):
    if ip is None:
        return
    items = ip if isinstance(ip, list) else [ip]
    if len(items) == 0:
        return
    lines.append(f'{indent}<dcssch:inputParameters>')
    for item in items:
        lines.append(f'{indent}\t<dcscor:item>')
        if 'use' in item and item.get('use') is not None and not item.get('use'):
            lines.append(f'{indent}\t\t<dcscor:use>false</dcscor:use>')
        lines.append(f'{indent}\t\t<dcscor:parameter>{esc_xml_text(str(item.get("parameter", "")))}</dcscor:parameter>')
        if 'choiceParameters' in item:
            cp_items = item.get('choiceParameters') or []
            if len(cp_items) == 0:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:ChoiceParameters"/>')
            else:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:ChoiceParameters">')
                for cp in cp_items:
                    lines.append(f'{indent}\t\t\t<dcscor:item>')
                    lines.append(f'{indent}\t\t\t\t<dcscor:choiceParameter>{esc_xml_text(str(cp.get("name", "")))}</dcscor:choiceParameter>')
                    for v in (cp.get('values') or []):
                        if isinstance(v, bool):
                            lines.append(f'{indent}\t\t\t\t<dcscor:value xsi:type="xs:boolean">{"true" if v else "false"}</dcscor:value>')
                        elif isinstance(v, (int, float)):
                            lines.append(f'{indent}\t\t\t\t<dcscor:value xsi:type="xs:decimal">{v}</dcscor:value>')
                        else:
                            lines.append(f'{indent}\t\t\t\t<dcscor:value xsi:type="dcscor:DesignTimeValue">{esc_xml_text(normalize_design_time_value(v))}</dcscor:value>')
                    lines.append(f'{indent}\t\t\t</dcscor:item>')
                lines.append(f'{indent}\t\t</dcscor:value>')
        elif 'choiceParameterLinks' in item:
            cpl_items = item.get('choiceParameterLinks') or []
            if len(cpl_items) == 0:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:ChoiceParameterLinks"/>')
            else:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:ChoiceParameterLinks">')
                for cpl in cpl_items:
                    lines.append(f'{indent}\t\t\t<dcscor:item>')
                    lines.append(f'{indent}\t\t\t\t<dcscor:choiceParameter>{esc_xml_text(str(cpl.get("name", "")))}</dcscor:choiceParameter>')
                    lines.append(f'{indent}\t\t\t\t<dcscor:value>{esc_xml_text(str(cpl.get("value", "")))}</dcscor:value>')
                    mode = str(cpl.get('mode') or 'Auto')
                    lines.append(f'{indent}\t\t\t\t<dcscor:mode xmlns:d8p1="http://v8.1c.ru/8.1/data/enterprise" xsi:type="d8p1:LinkedValueChangeMode">{mode}</dcscor:mode>')
                    lines.append(f'{indent}\t\t\t</dcscor:item>')
                lines.append(f'{indent}\t\t</dcscor:value>')
        elif 'typeLink' in item:
            # Связь по типу (dcscor:TypeLink) — field + linkItem (структурное значение параметра).
            tl = item.get('typeLink') or {}
            lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:TypeLink">')
            if tl.get('field') is not None:
                lines.append(f'{indent}\t\t\t<dcscor:field>{esc_xml_text(str(tl.get("field")))}</dcscor:field>')
            if tl.get('linkItem') is not None:
                lines.append(f'{indent}\t\t\t<dcscor:linkItem>{esc_xml_text(str(tl.get("linkItem")))}</dcscor:linkItem>')
            lines.append(f'{indent}\t\t</dcscor:value>')
        elif 'value' in item:
            val = item.get('value')
            if isinstance(val, bool):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:boolean">{"true" if val else "false"}</dcscor:value>')
            elif isinstance(val, (int, float)):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:decimal">{val}</dcscor:value>')
            elif isinstance(val, dict):
                emit_dl_mltext(lines, f'{indent}\t\t', 'dcscor:value', val)
            else:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:string">{esc_xml_text(str(val))}</dcscor:value>')
        lines.append(f'{indent}\t</dcscor:item>')
    lines.append(f'{indent}</dcssch:inputParameters>')


# ── dataParameters (значения параметров запроса в настройках компоновки) — порт из skd ──


def _test_empty_value(v):
    if v is None:
        return True
    s = str(v).strip()
    return s == '' or s == '_' or s.lower() == 'null'


def emit_empty_value(lines, type_str, indent, tag_prefix='', value_list_allowed=False):
    type_str = get_value_kind_type(type_str)
    if value_list_allowed:
        return
    t = type_str or ''
    t_bare = t[3:] if t.startswith('xs:') else t
    pf = tag_prefix
    if t == '':
        lines.append(f'{indent}<{pf}value xsi:nil="true"/>')
    elif t == 'StandardPeriod':
        lines.append(f'{indent}<{pf}value xsi:type="v8:StandardPeriod">')
        lines.append(f'{indent}\t<v8:variant xsi:type="v8:StandardPeriodVariant">Custom</v8:variant>')
        lines.append(f'{indent}\t<v8:startDate>0001-01-01T00:00:00</v8:startDate>')
        lines.append(f'{indent}\t<v8:endDate>0001-01-01T00:00:00</v8:endDate>')
        lines.append(f'{indent}</{pf}value>')
    elif re.match(r'^string', t_bare):
        lines.append(f'{indent}<{pf}value xsi:type="xs:string"/>')
    elif re.match(r'^(date|time)', t_bare):
        lines.append(f'{indent}<{pf}value xsi:type="xs:dateTime">0001-01-01T00:00:00</{pf}value>')
    elif re.match(r'^decimal', t_bare):
        lines.append(f'{indent}<{pf}value xsi:type="xs:decimal">0</{pf}value>')
    elif t_bare == 'boolean':
        lines.append(f'{indent}<{pf}value xsi:type="xs:boolean">false</{pf}value>')
    else:
        lines.append(f'{indent}<{pf}value xsi:nil="true"/>')


def parse_data_param_shorthand(s):
    result = {'parameter': '', 'value': None, 'use': True, 'userSettingID': None, 'viewMode': None}
    if '@user' in s:
        result['userSettingID'] = 'auto'; s = re.sub(r'\s*@user', '', s)
    if '@off' in s:
        result['use'] = False; s = re.sub(r'\s*@off', '', s)
    if '@quickAccess' in s:
        result['viewMode'] = 'QuickAccess'; s = re.sub(r'\s*@quickAccess', '', s)
    if '@normal' in s:
        result['viewMode'] = 'Normal'; s = re.sub(r'\s*@normal', '', s)
    s = s.strip()
    m = re.match(r'^([^=]+)=\s*(.+)$', s)
    if m:
        result['parameter'] = m.group(1).strip()
        val_str = m.group(2).strip()
        if val_str in _DP_PERIOD_VARIANTS:
            result['value'] = {'variant': val_str}
        elif re.match(r'^\d{4}-\d{2}-\d{2}T', val_str):
            result['value'] = val_str
        elif val_str in ('true', 'false'):
            result['value'] = (val_str == 'true')
        else:
            result['value'] = val_str
    else:
        result['parameter'] = s
    return result


def emit_data_parameters(lines, items, indent, block_view_mode=None):
    if not items or len(items) == 0:
        return
    lines.append(f'{indent}<dcsset:dataParameters>')
    for dp in items:
        if isinstance(dp, str):
            parsed = parse_data_param_shorthand(dp)
            dp = {'parameter': parsed['parameter']}
            if parsed['value'] is not None:
                dp['value'] = parsed['value']
            if not get_dsl_bool(parsed, ['use'], True):
                dp['use'] = False
            if parsed['userSettingID']:
                dp['userSettingID'] = parsed['userSettingID']
            if parsed['viewMode']:
                dp['viewMode'] = parsed['viewMode']
        lines.append(f'{indent}\t<dcscor:item xsi:type="dcsset:SettingsParameterValue">')
        if (not get_dsl_bool(dp, ['use'], True)):
            lines.append(f'{indent}\t\t<dcscor:use>false</dcscor:use>')
        lines.append(f'{indent}\t\t<dcscor:parameter>{esc_xml_text(str(dp.get("parameter", "")))}</dcscor:parameter>')
        vtype = get_value_kind_type(str(dp.get('valueType') or ''))
        val = dp.get('value')
        if isinstance(val, list):
            # Список значений параметра (valueListAllowed) — отдельный <dcscor:value> на каждое.
            avtype = str(dp.get('valueType', ''))
            for v in val:
                v_str = ('true' if v else 'false') if isinstance(v, bool) else str(v)
                if re.match(r'^[a-zA-Z]+:', avtype):
                    av_str = normalize_design_time_value(v_str) if avtype == 'dcscor:DesignTimeValue' else v_str
                    lines.append(f'{indent}\t\t<dcscor:value xsi:type="{avtype}">{esc_xml_text(av_str)}</dcscor:value>')
                elif re.match(r'^(ПланСчетов|Справочник|Перечисление|Документ|ПланВидовХарактеристик|ПланВидовРасчета|БизнесПроцесс|Задача|РегистрСведений|ПланОбмена)\.', v_str) or re.match(r'^(ChartOfAccounts|Catalog|Enum|Document|ChartOfCharacteristicTypes|ChartOfCalculationTypes|BusinessProcess|Task|InformationRegister|ExchangePlan)\.', v_str):
                    lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:DesignTimeValue">{esc_xml_text(normalize_design_time_value(v_str))}</dcscor:value>')
                else:
                    lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:string">{esc_xml_text(v_str)}</dcscor:value>')
        elif get_dsl_bool(dp, ['nilValue'], False):
            lines.append(f'{indent}\t\t<dcscor:value xsi:nil="true"/>')
        elif _test_empty_value(val) and vtype:
            emit_empty_value(lines, vtype, f'{indent}\t\t', tag_prefix='dcscor:', value_list_allowed=False)
        elif _test_empty_value(val):
            pass  # нет значения → не эмитим value-узел (form дин-список: use=false плейсхолдер)
        elif val is not None:
            if isinstance(val, dict) and val.get('variant'):
                variant = str(val.get('variant'))
                has_date = 'date' in val
                has_sd = 'startDate' in val
                is_sbd = has_date or (not has_sd and variant.startswith('BeginningOf'))
                if is_sbd:
                    lines.append(f'{indent}\t\t<dcscor:value xsi:type="v8:StandardBeginningDate">')
                    lines.append(f'{indent}\t\t\t<v8:variant xsi:type="v8:StandardBeginningDateVariant">{esc_xml_text(variant)}</v8:variant>')
                    if variant == 'Custom':
                        d = str(val.get('date') or '0001-01-01T00:00:00')
                        lines.append(f'{indent}\t\t\t<v8:date>{esc_xml_text(d)}</v8:date>')
                    lines.append(f'{indent}\t\t</dcscor:value>')
                else:
                    lines.append(f'{indent}\t\t<dcscor:value xsi:type="v8:StandardPeriod">')
                    lines.append(f'{indent}\t\t\t<v8:variant xsi:type="v8:StandardPeriodVariant">{esc_xml_text(variant)}</v8:variant>')
                    if variant == 'Custom':
                        sd = str(val.get('startDate') or '0001-01-01T00:00:00')
                        ed = str(val.get('endDate') or '0001-01-01T00:00:00')
                        lines.append(f'{indent}\t\t\t<v8:startDate>{esc_xml_text(sd)}</v8:startDate>')
                        lines.append(f'{indent}\t\t\t<v8:endDate>{esc_xml_text(ed)}</v8:endDate>')
                    lines.append(f'{indent}\t\t</dcscor:value>')
            elif re.match(r'^[a-zA-Z]+:', vtype):
                v_str = str(val).lower() if isinstance(val, bool) else str(val)
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="{vtype}">{esc_xml_text(v_str)}</dcscor:value>')
            elif vtype == 'boolean' or isinstance(val, bool):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:boolean">{esc_xml_text(str(val).lower())}</dcscor:value>')
            elif re.match(r'^date', vtype) or re.match(r'^\d{4}-\d{2}-\d{2}T', str(val)):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:dateTime">{esc_xml_text(str(val))}</dcscor:value>')
            elif re.match(r'^decimal', vtype):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:decimal">{esc_xml_text(str(val))}</dcscor:value>')
            elif re.match(r'^string', vtype):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:string">{esc_xml_text(str(val))}</dcscor:value>')
            elif re.match(r'^(ПланСчетов|Справочник|Перечисление|Документ|ПланВидовХарактеристик|ПланВидовРасчета|БизнесПроцесс|Задача|РегистрСведений|ПланОбмена)\.', str(val)) or re.match(r'^(ChartOfAccounts|Catalog|Enum|Document|ChartOfCharacteristicTypes|ChartOfCalculationTypes|BusinessProcess|Task|InformationRegister|ExchangePlan)\.', str(val)):
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="dcscor:DesignTimeValue">{esc_xml_text(normalize_design_time_value(val))}</dcscor:value>')
            else:
                lines.append(f'{indent}\t\t<dcscor:value xsi:type="xs:string">{esc_xml_text(str(val))}</dcscor:value>')
        if dp.get('viewMode'):
            lines.append(f'{indent}\t\t<dcsset:viewMode>{esc_xml_text(str(dp["viewMode"]))}</dcsset:viewMode>')
        if dp.get('userSettingID'):
            uid = new_uuid() if str(dp['userSettingID']) == 'auto' else str(dp['userSettingID'])
            lines.append(f'{indent}\t\t<dcsset:userSettingID>{esc_xml_text(uid)}</dcsset:userSettingID>')
        if dp.get('userSettingPresentation'):
            emit_us_presentation(lines, f'{indent}\t\t', 'dcsset:userSettingPresentation', dp['userSettingPresentation'])
        lines.append(f'{indent}\t</dcscor:item>')
    if block_view_mode is not None:
        lines.append(f'{indent}\t<dcsset:viewMode>{esc_xml_text(str(block_view_mode))}</dcsset:viewMode>')
    lines.append(f'{indent}</dcsset:dataParameters>')


def emit_dl_parameter(lines, p, parsed, indent):
    is_obj = not isinstance(p, str)
    lines.append(f'{indent}<Parameter>')
    ci = f'{indent}\t'
    lines.append(f'{ci}<dcssch:name>{esc_xml_text(parsed["name"])}</dcssch:name>')
    # Title: явный override (shorthand [..] / объект title/presentation) или авто из имени.
    title = None
    if parsed.get('title'):
        title = parsed['title']
    elif is_obj and p.get('title'):
        title = p['title']
    elif is_obj and p.get('presentation'):
        title = p['presentation']
    if title is None or (isinstance(title, str) and title == ''):
        title = title_from_name(parsed['name'])
    emit_dl_mltext(lines, ci, 'dcssch:title', title)
    # valueType
    if parsed.get('type'):
        emit_dl_value_type(lines, parsed['type'], ci)
    # value (дефолт nil; при valueListAllowed пустое — опускаем)
    vla = to_dsl_bool(parsed.get('valueListAllowed'), 'valueListAllowed', False)
    pv = parsed.get('value')
    if isinstance(pv, list):
        for v in pv:
            emit_dl_value(lines, parsed.get('type', ''), v, ci, False)
    elif parsed.get('value_explicit') and pv is not None and str(pv) == '' and (str(parsed.get('type', '')) == '' or re.match(r'^string', get_value_kind_type(str(parsed.get('type', ''))))):
        # Явный пустой СТРОКОВЫЙ параметр (value:"" от декомпилятора) → типизированный пустой
        # <dcssch:value xsi:type="xs:string"/>, НЕ nil. Решается ФОРМОЙ value (""→typed-empty,
        # null/отсутствие→nil), независимо от valueListAllowed; декомпилятор различает ""/null.
        # Корпус: 26 xs:string typed-empty.
        lines.append(f'{ci}<dcssch:value xsi:type="xs:string"/>')
    elif vla and is_dl_empty_value(pv) and parsed.get('value_explicit'):
        # valueListAllowed + явный пустой (value:null от декомпилятора) → платформа пишет nil
        lines.append(f'{ci}<dcssch:value xsi:nil="true"/>')
    else:
        emit_dl_value(lines, parsed.get('type', ''), pv, ci, vla)
    # useRestriction — ВСЕГДА; дефолт true; false только при явном useRestriction:false.
    ur = True
    if is_obj and 'useRestriction' in p:
        ur = to_dsl_bool(p['useRestriction'], 'useRestriction', False)
    lines.append(f'{ci}<dcssch:useRestriction>{"true" if ur else "false"}</dcssch:useRestriction>')
    # expression
    expr = str(p['expression']) if (is_obj and p.get('expression')) else None
    if expr:
        lines.append(f'{ci}<dcssch:expression>{esc_xml_text(expr)}</dcssch:expression>')
    # availableValues
    if is_obj and p.get('availableValues'):
        for av in p['availableValues']:
            emit_dl_available_value(lines, av, parsed.get('type', ''), ci)
    # valueListAllowed
    if vla:
        lines.append(f'{ci}<dcssch:valueListAllowed>true</dcssch:valueListAllowed>')
    # availableAsField=false (hidden или явный)
    aaf = None
    if get_dsl_bool(parsed, ['hidden'], False):
        aaf = False
    if is_obj and 'availableAsField' in p:
        aaf = to_dsl_bool(p['availableAsField'], 'availableAsField', False)
    if aaf is False:
        lines.append(f'{ci}<dcssch:availableAsField>false</dcssch:availableAsField>')
    # inputParameters
    if is_obj and p.get('inputParameters'):
        emit_dl_input_parameters(lines, p['inputParameters'], ci)
    # denyIncompleteValues
    if is_obj and get_dsl_bool(p, ['denyIncompleteValues'], False):
        lines.append(f'{ci}<dcssch:denyIncompleteValues>true</dcssch:denyIncompleteValues>')
    # use
    if is_obj and p.get('use'):
        lines.append(f'{ci}<dcssch:use>{esc_xml_text(str(p["use"]))}</dcssch:use>')
    lines.append(f'{indent}</Parameter>')


def emit_dl_parameters(lines, params, indent):
    if not params:
        return
    for p in params:
        if isinstance(p, str):
            parsed = parse_dl_param_shorthand(p)
        else:
            resolved_type = ''
            if p.get('type'):
                if isinstance(p['type'], list):
                    resolved_type = ' | '.join(resolve_type_str(str(x)) for x in p['type'])
                else:
                    resolved_type = resolve_type_str(str(p['type']))
            elif p.get('valueType'):
                resolved_type = resolve_type_str(str(p['valueType']))
            parsed = {'name': str(p.get('name', '')), 'type': resolved_type,
                      'value': p.get('value') if 'value' in p else None,
                      'value_explicit': ('value' in p), 'title': None}
            if get_dsl_bool(p, ['valueListAllowed'], False):
                parsed['valueListAllowed'] = True
            if get_dsl_bool(p, ['hidden'], False):
                parsed['hidden'] = True
        emit_dl_parameter(lines, p, parsed, indent)


def emit_attributes(lines, attrs, indent, conditional_appearance=None):
    has_ca = bool(conditional_appearance) and len(conditional_appearance) > 0
    # Платформа ВСЕГДА эмитит <Attributes> (100% корпуса; 162 формы — пустой <Attributes/>).
    if (not attrs or len(attrs) == 0) and not has_ca:
        lines.append(f'{indent}<Attributes/>')
        return
    if not attrs or len(attrs) == 0:
        # Нет реквизитов, но есть условное оформление (последний child <Attributes>)
        lines.append(f'{indent}<Attributes>')
        emit_conditional_appearance(lines, conditional_appearance, f'{indent}\t', wrap_tag='ConditionalAppearance')
        lines.append(f'{indent}</Attributes>')
        return

    lines.append(f'{indent}<Attributes>')
    seen_attrs = set()
    for attr in attrs:
        attr_id = new_id()
        attr_name = str(attr['name'])
        _ensure_unique(attr_name, seen_attrs, 'attribute')

        lines.append(f'{indent}\t<Attribute name="{attr_name}" id="{attr_id}">')
        inner = f'{indent}\t\t'

        # Title атрибута (зеркало emit_title): нет ключа → авто-вывод из имени (кроме main);
        # title "" → подавить; непустой → эмитить как есть.
        if 'title' in attr:
            if attr.get('title'):
                emit_mltext(lines, inner, 'Title', attr['title'])
        elif attr.get('main') is not True:
            emit_mltext(lines, inner, 'Title', title_from_name(attr_name))

        # Type
        if attr.get('type'):
            emit_type(lines, str(attr['type']), inner)
        else:
            lines.append(f'{inner}<Type/>')
        # valueType: ОписаниеТипов значений ValueList → <Settings xsi:type="v8:TypeDescription">
        # (та же грамматика типа, включая составной "A | B"). Forgiving-синонимы.
        # Три состояния: нет ключа → нет Settings; "" → пустой <Settings…/>; тип → с типом.
        vt_spec = None
        has_vt = False
        for k in ('valueType', 'typeDescription', 'описаниеТипов', 'типЗначений'):
            if k in attr:
                vt_spec = attr[k]
                has_vt = True
                break
        if has_vt:
            emit_type(lines, '' if vt_spec is None else str(vt_spec), inner, tag="Settings", tag_attrs=' xsi:type="v8:TypeDescription"')
        # Planner design-time <Settings xsi:type="pl:Planner"> (встроенный конфиг планировщика).
        if attr.get('planner') is not None:
            emit_planner_settings(lines, attr['planner'], inner)
        # Chart/GanttChart design-time <Settings> (тип выводится из типа реквизита).
        if attr.get('chart') is not None:
            ctype = 'd4p1:GanttChart' if 'GanttChart' in str(attr.get('type', '')) else 'd4p1:Chart'
            emit_chart_settings(lines, attr['chart'], inner, ctype)

        if get_dsl_bool(attr, ['main'], False):
            lines.append(f'{inner}<MainAttribute>true</MainAttribute>')
        # Доступ по ролям: просмотр/редактирование (порядок схемы: View → Edit, после MainAttribute)
        if attr.get('view') is not None:
            emit_xr_flag(lines, 'View', attr.get('view'), inner)
        if attr.get('edit') is not None:
            emit_xr_flag(lines, 'Edit', attr.get('edit'), inner)
        main_saved = False
        if get_dsl_bool(attr, ['main'], False) and attr.get('type'):
            t = str(attr['type'])
            main_saved = bool(re.match(r'^(CatalogObject|DocumentObject|ChartOfAccountsObject|ChartOfCalculationTypesObject|ChartOfCharacteristicTypesObject|ExchangePlanObject|BusinessProcessObject|TaskObject)\.', t)) or ('RecordManager.' in t)
        # Явный ключ savedData побеждает (в т.ч. False → суппресс авто-вывода main_saved); нет ключа → авто.
        emit_saved = get_dsl_bool(attr, ['savedData'], False) if 'savedData' in attr else main_saved
        if emit_saved:
            lines.append(f'{inner}<SavedData>true</SavedData>')
        # Save: сохранение значения реквизита в пользовательских настройках. true → <Field>имя</Field>;
        # строка/массив → под-поля с авто-префиксом "имя." (путь с точкой / UUID / =имя — как есть).
        # Нет ключа или false → не эмитим.
        if 'save' in attr and attr['save'] is not None:
            save_fields = []
            sv = attr['save']
            if isinstance(sv, bool):
                if sv:
                    save_fields.append(attr_name)
            else:
                for e in (sv if isinstance(sv, (list, tuple)) else [sv]):
                    fld = str(e)
                    if not fld:
                        continue
                    if fld != attr_name and '.' not in fld and not re.match(r'^\d+/\d+', fld):
                        fld = f'{attr_name}.{fld}'
                    if fld not in save_fields:
                        save_fields.append(fld)
            if save_fields:
                lines.append(f'{inner}<Save>')
                for f in save_fields:
                    lines.append(f'{inner}\t<Field>{esc_xml_text(f)}</Field>')
                lines.append(f'{inner}</Save>')
        # Проверка заполнения → <FillCheck> (реальный тег; <FillChecking> в схеме нет).
        # bool true → ShowError; строка → verbatim. Синоним fillChecking.
        fc_raw = attr['fillCheck'] if 'fillCheck' in attr else attr.get('fillChecking')
        if fc_raw:
            fcv = 'ShowError' if isinstance(fc_raw, bool) else str(fc_raw)
            lines.append(f'{inner}<FillCheck>{fcv}</FillCheck>')

        # UseAlways: поля, всегда читаемые. Две формы DSL сливаются:
        #  attr.useAlways[] (короткие имена) + columns с useAlways:true → <Field>ИмяРеквизита.Поле</Field>.
        ua_fields = []
        for e in (attr.get('useAlways') or []):
            fld = str(e)
            # Префикс "ИмяРеквизита." добавляем к коротким именам. Поля дин-списка с маркером "~"
            # (query-поля, ~13% корпуса) — префикс ставится ПОСЛЕ "~": ~Остановлен → ~Список.Остановлен.
            # Полная форма (~Список.Остановлен / Список.Остановлен) — verbatim (forgiving ввод).
            if fld.startswith('~'):
                bare = fld[1:]
                if not re.match(r'^' + re.escape(attr_name) + r'\.', bare):
                    bare = f'{attr_name}.{bare}'
                fld = f'~{bare}'
            elif not re.match(r'^' + re.escape(attr_name) + r'\.', fld) and not re.match(r'^\d+/\d+', fld):
                # UUID-ссылка (1/0:GUID) — НЕ префиксуем (платформа хранит её без "имя.")
                fld = f'{attr_name}.{fld}'
            if fld not in ua_fields:
                ua_fields.append(fld)
        for col in (attr.get('columns') or []):
            if get_dsl_bool(col, ['useAlways'], False):
                fld = f'{attr_name}.{col["name"]}'
                if fld not in ua_fields:
                    ua_fields.append(fld)
        if ua_fields:
            lines.append(f'{inner}<UseAlways>')
            for f in ua_fields:
                lines.append(f'{inner}\t<Field>{f}</Field>')
            lines.append(f'{inner}</UseAlways>')

        emit_functional_options(lines, attr.get('functionalOptions'), inner)

        # Columns: прямые <Column> + <AdditionalColumns table="X"> (доп. колонки табличных частей объекта).
        # Прямые сначала, затем AdditionalColumns-группы. Для дин-списка (settings) прямые НЕ эмитим.
        has_direct_cols = bool(attr.get('columns')) and len(attr['columns']) > 0 and not attr.get('settings')
        has_add_cols = bool(attr.get('additionalColumns')) and len(attr['additionalColumns']) > 0
        if has_direct_cols or has_add_cols:
            lines.append(f'{inner}<Columns>')
            if has_direct_cols:
                seen_cols = set()  # колонки уникальны в пределах своего реквизита
                for col in attr['columns']:
                    _ensure_unique(str(col['name']), seen_cols, f"column of '{attr_name}'")
                    emit_attr_column(lines, col, f'{inner}\t')
            if has_add_cols:
                for ac in attr['additionalColumns']:
                    # Пустой список колонок задаётся ЯВНО (`"columns": []`) — это законная форма,
                    # платформа так пишет таблицу, у которой доп. колонок нет. А вот отсутствие ключа
                    # — недосказанность автора: «доп. колонки есть», а какие, не указано. PS-порт на
                    # этом падал с «Не удается индексировать в массив NULL» (@($null).Count = 1).
                    if ac.get('columns') is None:
                        print(f"additionalColumns group for table '{ac['table']}': key 'columns' is missing "
                              "— list the columns, or pass an empty array for a table without extra columns",
                              file=sys.stderr)
                        sys.exit(1)
                    ac_cols = ac['columns']
                    if not ac_cols:
                        # Явно пустая группа → self-closing (как платформа)
                        lines.append(f'{inner}\t<AdditionalColumns table="{ac["table"]}"/>')
                        continue
                    lines.append(f'{inner}\t<AdditionalColumns table="{ac["table"]}">')
                    seen_ac_cols = set()  # уникальность в пределах группы AdditionalColumns
                    for col in ac_cols:
                        _ensure_unique(str(col['name']), seen_ac_cols, f"column of '{attr_name}'")
                        emit_attr_column(lines, col, f'{inner}\t\t')
                    lines.append(f'{inner}\t</AdditionalColumns>')
            lines.append(f'{inner}</Columns>')

        # Settings (динамический список)
        if attr.get('settings'):
            s = attr['settings']
            lines.append(f'{inner}<Settings xsi:type="DynamicList">')
            si = f'{inner}\t'
            # Порядок платформы: AutoFillAvailableFields, ManualQuery, DynamicDataRead, QueryText, Field*, MainTable, ListSettings
            # AutoFillAvailableFields — дефолт true; эмитим только при заданном ключе (отклонение).
            if s.get('autoFillAvailableFields') is not None:
                lines.append(f'{si}<AutoFillAvailableFields>{"true" if s["autoFillAvailableFields"] else "false"}</AutoFillAvailableFields>')
            # Порядок платформы: ManualQuery, DynamicDataRead, QueryText, Field*, MainTable, ListSettings
            has_query = bool(s.get('query') and str(s['query']).strip())
            # Явный ключ manualQuery (в т.ч. False) ПОБЕЖДАЕТ эвристику has_query (платформа изредка
            # хранит QueryText при ManualQuery=false — декомпилятор фиксирует отклонение).
            if s.get('manualQuery') is not None:
                mq = 'true' if s['manualQuery'] else 'false'
            else:
                mq = 'true' if has_query else 'false'
            lines.append(f'{si}<ManualQuery>{mq}</ManualQuery>')
            # DynamicDataRead: дефолт true; false только при явном отключении
            ddr = 'false' if (not get_dsl_bool(s, ['dynamicDataRead'], True)) else 'true'
            lines.append(f'{si}<DynamicDataRead>{ddr}</DynamicDataRead>')
            if has_query:
                qtext = resolve_text_from_file(str(s['query']), QUERY_BASE_DIR)
                lines.append(f'{si}<QueryText>{esc_xml_text(qtext)}</QueryText>')
            # Явные поля набора (редко): override title/dataPath
            if s.get('fields'):
                for fld in s['fields']:
                    # Тип поля набора: DataSetFieldField (дефолт) vs DataSetFieldNestedDataSet
                    # (поле-вложенный набор = реквизит табличной части; маркер nested).
                    # folder = папка-группировка полей (DataSetFieldFolder, без <field>); nested = вложенный набор.
                    is_folder = to_dsl_bool(fld.get('folder'), 'folder', False)
                    ftype = 'DataSetFieldNestedDataSet' if fld.get('nested') else ('DataSetFieldFolder' if is_folder else 'DataSetFieldField')
                    lines.append(f'{si}<Field xsi:type="dcssch:{ftype}">')
                    # dataPath: явный (включая "" → self-closing) побеждает; иначе fallback на field.
                    if fld.get('dataPath') is not None:
                        dp = str(fld.get('dataPath'))
                    elif is_folder:
                        dp = ''
                    else:
                        dp = str(fld.get('field', ''))
                    if dp == '':
                        lines.append(f'{si}\t<dcssch:dataPath/>')
                    else:
                        lines.append(f'{si}\t<dcssch:dataPath>{esc_xml_text(dp)}</dcssch:dataPath>')
                    if not is_folder:
                        lines.append(f'{si}\t<dcssch:field>{esc_xml_text(str(fld.get("field", "")))}</dcssch:field>')
                    if fld.get('title'):
                        lines.append(f'{si}\t<dcssch:title xsi:type="v8:LocalStringType">')
                        emit_ml_items(lines, f'{si}\t\t', fld['title'])
                        lines.append(f'{si}\t</dcssch:title>')
                    # Ограничения использования поля — после title, перед presentationExpression
                    emit_restrict_block(lines, 'useRestriction', fld.get('useRestriction'), f'{si}\t')
                    emit_restrict_block(lines, 'attributeUseRestriction', fld.get('attributeUseRestriction'), f'{si}\t')
                    # presentationExpression поля — перед valueType (порядок исходника)
                    if fld.get('presentationExpression'):
                        lines.append(f'{si}\t<dcssch:presentationExpression>{esc_xml_text(str(fld["presentationExpression"]))}</dcssch:presentationExpression>')
                    # valueType поля набора (тип значения; вычисляемые/кастомные поля)
                    if fld.get('valueType'):
                        emit_dl_value_type(lines, fld['valueType'], f'{si}\t')
                    # appearance поля (формат/оформление) — после valueType (порядок исходника)
                    if fld.get('appearance'):
                        lines.append(f'{si}\t<dcssch:appearance>')
                        for ak, av in fld['appearance'].items():
                            emit_appearance_value(lines, ak, av, f'{si}\t\t')
                        lines.append(f'{si}\t</dcssch:appearance>')
                    # inputParameters поля (связь по параметрам выбора) — в конце
                    if fld.get('inputParameters'):
                        emit_dl_input_parameters(lines, fld['inputParameters'], f'{si}\t')
                    lines.append(f'{si}</Field>')
            # Вычисляемые поля DataSet (<CalculatedField>) — после Field*, до Parameter*.
            emit_calc_fields(lines, s.get('calculatedFields'), si)
            # Schema-параметры дин-списка (DataCompositionSchemaParameter) — после Field*, до MainTable.
            emit_dl_parameters(lines, s.get('parameters'), si)
            # Ключ набора (query-based список без MainTable): KeyType (RowNumber/FieldValue/RowKey)
            # + KeyField* — после Parameter*, до MainTable. Захват/эмит факт. значений.
            if s.get('keyType'):
                lines.append(f'{si}<KeyType>{esc_xml_text(str(s["keyType"]))}</KeyType>')
            if s.get('keyFields'):
                for kf in s['keyFields']:
                    lines.append(f'{si}<KeyField>{esc_xml_text(str(kf))}</KeyField>')
            if s.get('mainTable'):
                lines.append(f'{si}<MainTable>{normalize_meta_type_ref(str(s["mainTable"]))}</MainTable>')
            # GetInvisibleFieldPresentations — после MainTable (дефолт true; эмитим только при заданном ключе = отклонении false).
            if s.get('getInvisibleFieldPresentations') is not None:
                lines.append(f'{si}<GetInvisibleFieldPresentations>{"true" if s["getInvisibleFieldPresentations"] else "false"}</GetInvisibleFieldPresentations>')
            # AutoSaveUserSettings — после MainTable (дефолт true; эмитим только при заданном ключе = отклонении).
            if s.get('autoSaveUserSettings') is not None:
                lines.append(f'{si}<AutoSaveUserSettings>{"true" if s["autoSaveUserSettings"] else "false"}</AutoSaveUserSettings>')
            # ListSettings: filter/order/conditionalAppearance (skd-грамматика) + каноничные блок-GUID.
            # Нет items → контейнеры всё равно эмитятся (blockMeta) = каноничный пустой скелет платформы.
            lsi = f'{si}\t'
            lines.append(f'{si}<ListSettings>')
            ls_open_idx = len(lines) - 1  # для self-closing, если внутри ничего не эмитнётся
            ls_shape = s.get('listSettings')
            if ls_shape is not None:
                # Частичная/минимальная форма скелета — эмитим ТОЛЬКО указанные части с их блок-метой.
                for tag, pv in ls_shape.items():
                    # Значение дескриптора: строка-код "vu" ИЛИ объект {meta, presentation}
                    # (контейнер несёт собственный userSettingPresentation — подпись настройки).
                    if isinstance(pv, dict):
                        meta = str(pv.get('meta', '')); bpres = pv.get('presentation')
                    else:
                        meta = str(pv); bpres = None
                    bvm = 'Normal' if 'v' in meta else None
                    if tag == 'filter':
                        bus = CANON_FILTER_ID if 'u' in meta else None
                        emit_filter(lines, s.get('filter'), lsi, block_view_mode=bvm, block_user_setting_id=bus, block_user_setting_presentation=bpres)
                    elif tag == 'order':
                        bus = CANON_ORDER_ID if 'u' in meta else None
                        emit_order(lines, s.get('order'), lsi, block_view_mode=bvm, block_user_setting_id=bus, block_user_setting_presentation=bpres)
                    elif tag == 'conditionalAppearance':
                        bus = CANON_CA_ID if 'u' in meta else None
                        emit_conditional_appearance(lines, s.get('conditionalAppearance'), lsi, block_view_mode=bvm, block_user_setting_id=bus, block_user_setting_presentation=bpres)
                    elif tag == 'itemsViewMode':
                        lines.append(f'{lsi}<dcsset:itemsViewMode>Normal</dcsset:itemsViewMode>')
                    elif tag == 'itemsUserSettingID':
                        lines.append(f'{lsi}<dcsset:itemsUserSettingID>{CANON_ITEMS_ID}</dcsset:itemsUserSettingID>')
                    elif tag == 'itemsUserSettingPresentation':
                        emit_us_presentation(lines, lsi, 'dcsset:itemsUserSettingPresentation', pv)
                    elif tag == 'dataParameters':
                        emit_data_parameters(lines, s.get('dataParameters'), lsi)
                    elif tag == 'structure':
                        emit_list_grouping(lines, get_list_grouping_value(s), lsi)
            else:
                # Полный каноничный скелет (умолчание, ~93% форм) — без изменений.
                emit_filter(lines, s.get('filter'), lsi, block_view_mode='Normal', block_user_setting_id=CANON_FILTER_ID)
                # dataParameters — после filter, до order (XSD-порядок ListSettings)
                if 'dataParameters' in s:
                    emit_data_parameters(lines, s.get('dataParameters'), lsi)
                emit_order(lines, s.get('order'), lsi, block_view_mode='Normal', block_user_setting_id=CANON_ORDER_ID)
                emit_conditional_appearance(lines, s.get('conditionalAppearance'), lsi, block_view_mode='Normal', block_user_setting_id=CANON_CA_ID)
                # Группировка строк списка (авторинг без round-trip дескриптора) — после CA, до itemsViewMode
                emit_list_grouping(lines, get_list_grouping_value(s), lsi)
                lines.append(f'{lsi}<dcsset:itemsViewMode>Normal</dcsset:itemsViewMode>')
                lines.append(f'{lsi}<dcsset:itemsUserSettingID>{CANON_ITEMS_ID}</dcsset:itemsUserSettingID>')
            if len(lines) - 1 == ls_open_idx:
                # Пустой дескриптор listSettings:{} (оригинал = <ListSettings/>) → зеркалим self-closing.
                lines[ls_open_idx] = f'{si}<ListSettings/>'
            else:
                lines.append(f'{si}</ListSettings>')
            lines.append(f'{inner}</Settings>')

        lines.append(f'{indent}\t</Attribute>')
    # Условное оформление формы — последний child <Attributes> (та же DCS-грамматика, что settings CA)
    emit_conditional_appearance(lines, conditional_appearance, f'{indent}\t', wrap_tag='ConditionalAppearance')
    lines.append(f'{indent}</Attributes>')


# --- Parameter emitter ---


def emit_parameters(lines, params, indent):
    if not params or len(params) == 0:
        return

    lines.append(f'{indent}<Parameters>')
    seen_params = set()
    for param in params:
        _ensure_unique(str(param['name']), seen_params, 'parameter')
        lines.append(f'{indent}\t<Parameter name="{param["name"]}">')
        inner = f'{indent}\t\t'

        emit_type(lines, str(param.get('type', '')), inner)

        if get_dsl_bool(param, ['key'], False):
            lines.append(f'{inner}<KeyParameter>true</KeyParameter>')

        lines.append(f'{indent}\t</Parameter>')
    lines.append(f'{indent}</Parameters>')


# --- Command emitter ---


def emit_commands(lines, cmds, indent):
    if not cmds or len(cmds) == 0:
        return

    lines.append(f'{indent}<Commands>')
    seen_cmds = set()
    for cmd in cmds:
        cmd_id = new_id()
        _ensure_unique(str(cmd['name']), seen_cmds, 'command')
        lines.append(f'{indent}\t<Command name="{cmd["name"]}" id="{cmd_id}">')
        inner = f'{indent}\t\t'

        # Заголовок команды (зеркало emit_title): ключ есть+непустой → эмитим; ключ есть+"" → суппресс
        # (в оригинале <Title> нет — не додумывать); ключ отсутствует → авто-вывод из имени.
        if 'title' in cmd:
            if cmd['title']:
                emit_mltext(lines, inner, 'Title', cmd['title'])
        else:
            cmd_title = title_from_name(str(cmd['name']))
            if cmd_title:
                emit_mltext(lines, inner, 'Title', cmd_title)

        if cmd.get('tooltip'):
            emit_mltext(lines, inner, 'ToolTip', cmd['tooltip'])

        # Порядок детей — как пишет платформа (XSD FormCommand, корпус без обратных случаев):
        # Title ToolTip Use Shortcut Picture Action FunctionalOptions Representation ModifiesSavedData
        # CurrentRowUse AssociatedTableElementId
        if cmd.get('use') is not None:
            emit_xr_flag(lines, 'Use', cmd.get('use'), inner)

        if cmd.get('shortcut'):
            lines.append(f'{inner}<Shortcut>{cmd["shortcut"]}</Shortcut>')

        emit_command_picture(lines, cmd.get('picture'), cmd.get('loadTransparent'), inner)

        # Обработчик; в расширении — с видом вызова (callType), или несколько: actions [{handler, callType}]
        if cmd.get('actions'):
            acts = cmd['actions'] if isinstance(cmd['actions'], list) else [cmd['actions']]
            for act in acts:
                ct = normalize_call_type(act.get('callType'), str(cmd.get('name', '')), 'Action')
                ct_attr = f' callType="{ct}"' if ct else ''
                lines.append(f'{inner}<Action{ct_attr}>{act.get("handler") if act.get("handler") is not None else ""}</Action>')
                register_handler(str(act.get('handler')) if act.get('handler') is not None else '', 'command')
        elif cmd.get('action'):
            ct = normalize_call_type(cmd.get('callType'), str(cmd.get('name', '')), 'Action')
            ct_attr = f' callType="{ct}"' if ct else ''
            lines.append(f'{inner}<Action{ct_attr}>{cmd["action"]}</Action>')
            register_handler(str(cmd['action']), 'command')

        emit_functional_options(lines, cmd.get('functionalOptions'), inner)

        # Значение — к перечислению команды (Text/Picture/TextPicture/Auto) приводит normalize_enum_tags
        if cmd.get('representation'):
            lines.append(f'{inner}<Representation>{cmd["representation"]}</Representation>')

        if get_dsl_bool(cmd, ['modifiesSavedData'], False):
            lines.append(f'{inner}<ModifiesSavedData>true</ModifiesSavedData>')

        if cmd.get('currentRowUse'):
            lines.append(f'{inner}<CurrentRowUse>{cmd["currentRowUse"]}</CurrentRowUse>')

        # Используемая таблица — имя элемента-таблицы (xsi:type обязателен).
        # Forgiving-ключи: table / associatedTableElementId (XML-тег) / ИспользуемаяТаблица (рус., регистр-незав.)
        _cmd_norm = {k.replace(' ', '').lower(): v for k, v in cmd.items()}
        cmd_table = (_cmd_norm.get('table') or _cmd_norm.get('associatedtableelementid')
                     or _cmd_norm.get('используемаятаблица'))
        if cmd_table:
            lines.append(f'{inner}<AssociatedTableElementId xsi:type="xs:string">{esc_xml_text(str(cmd_table))}</AssociatedTableElementId>')

        lines.append(f'{indent}\t</Command>')
    lines.append(f'{indent}</Commands>')


# Командный интерфейс формы (<CommandInterface>): панели CommandBar + NavigationPanel.
# Элемент: строка (голый command, Type=Auto) или dict. Порядок тегов:
# Command, Type(деф. Auto), Attribute, CommandGroup, Index, DefaultVisible, Visible(xr-flag).


def _resolve_command_group_key(key, panel_tag):
    """Ключ-группа древовидной формы → CommandGroup (зависит от панели); иначе verbatim."""
    k = re.sub(r'\s', '', str(key)).lower()
    if panel_tag == 'NavigationPanel':
        m = {'important': 'FormNavigationPanelImportant', 'важное': 'FormNavigationPanelImportant',
             'goto': 'FormNavigationPanelGoTo', 'перейти': 'FormNavigationPanelGoTo',
             'seealso': 'FormNavigationPanelSeeAlso', 'смтакже': 'FormNavigationPanelSeeAlso'}
    else:
        m = {'important': 'FormCommandBarImportant', 'важное': 'FormCommandBarImportant',
             'createbasedon': 'FormCommandBarCreateBasedOn', 'создатьнаосновании': 'FormCommandBarCreateBasedOn'}
    return m.get(k, key)


def emit_command_interface(lines, ci, indent):
    if not ci:
        return
    inner = f'{indent}\t'
    panels = [
        # Порядок панелей — как в выгрузке: панель навигации раньше командной (607 из 607 форм корпуса)
        ('NavigationPanel', ('navigationPanel', 'панельНавигации', 'ПанельНавигации')),
        ('CommandBar', ('commandBar', 'команднаяПанель', 'КоманднаяПанель')),
    ]
    present = []
    for tag, syns in panels:
        items = None
        for syn in syns:
            if isinstance(ci, dict) and syn in ci:
                items = ci[syn]
                break
        if items is not None:
            present.append((tag, items))
    if not present:
        return
    lines.append(f'{indent}<CommandInterface>')
    for tag, items in present:
        lines.append(f'{inner}<{tag}>')
        # Нормализация: плоский список пар (элемент, group-из-дерева). dict → древовидная форма.
        flat = []
        if isinstance(items, dict):
            for gkey, gitems in items.items():
                grp_tree = _resolve_command_group_key(gkey, tag)
                for it in gitems:
                    flat.append((it, grp_tree))
        else:
            for it in items:
                flat.append((it, None))
        for item, tree_group in flat:
            if isinstance(item, str):
                cmd, typ, attr, grp, idx, dv, vis = item, 'Auto', None, None, None, None, None
            else:
                cmd = get_el_prop(item, ('command', 'команда'))
                typ = get_el_prop(item, ('type', 'тип')) or 'Auto'
                attr = get_el_prop(item, ('attribute', 'реквизит'))
                grp = get_el_prop(item, ('group', 'группа', 'группаКоманд'))
                idx = get_el_prop(item, ('index', 'индекс'))
                dv = get_el_prop(item, ('defaultVisible', 'видимость', 'видимостьПоУмолчанию'))
                vis = get_el_prop(item, ('visible', 'видимостьПоРолям', 'настройкаВидимости'))
            # group из дерева побеждает (если задан и непустой); явный group элемента — фолбэк
            if tree_group:
                grp = tree_group
            lines.append(f'{inner}\t<Item>')
            lines.append(f'{inner}\t\t<Command>{esc_xml_text(str(cmd))}</Command>')
            lines.append(f'{inner}\t\t<Type>{typ}</Type>')
            if attr:
                lines.append(f'{inner}\t\t<Attribute>{esc_xml_text(str(attr))}</Attribute>')
            if grp:
                lines.append(f'{inner}\t\t<CommandGroup>{esc_xml_text(str(grp))}</CommandGroup>')
            if idx is not None:
                lines.append(f'{inner}\t\t<Index>{idx}</Index>')
            if dv is not None:
                lines.append(f'{inner}\t\t<DefaultVisible>{"true" if dv else "false"}</DefaultVisible>')
            if vis is not None:
                emit_xr_flag(lines, 'Visible', vis, f'{inner}\t\t')
            lines.append(f'{inner}\t</Item>')
        lines.append(f'{inner}</{tag}>')
    lines.append(f'{indent}</CommandInterface>')


# --- Properties emitter ---


def get_form_root_rank(tag):
    order = FORM_ROOT_TAG_ORDER.split(' ')
    if tag not in order:
        return order.index('AutoCommandBar') - 0.5
    return order.index(tag)


def emit_properties(lines, props, indent):
    if not props:
        return

    for p_name, p_value in props.items():
        xml_name = PROP_MAP.get(p_name)
        if not xml_name:
            # Auto PascalCase
            xml_name = p_name[0].upper() + p_name[1:]

        # Пустая строка = суппресс-маркер (напр. autoTitle:"" — не эмитить и не додумывать)
        if isinstance(p_value, str) and p_value == '':
            continue
        # Convert boolean to lowercase
        if isinstance(p_value, bool):
            val = 'true' if p_value else 'false'
        else:
            val = str(p_value)
        lines.append(f'{indent}<{xml_name}>{esc_xml_text(val)}</{xml_name}>')


def _normalize_synonyms(el):
    if not isinstance(el, dict):
        return
    # Companion-панели (объект/массив-значение) → commandBar/contextMenu
    normalize_panel_synonyms(el)
    # Тип-синонимы: commandBar/autoCommandBar → элемент-тип ТОЛЬКО при строковом значении
    synonyms = {'commandBar': 'cmdBar', 'autoCommandBar': 'autoCmdBar', 'extTooltip': 'extendedTooltip'}
    for src, dst in synonyms.items():
        if src in el and dst not in el:
            if src in STR_ONLY_TYPE_SYNONYMS and not isinstance(el[src], str):
                continue
            el[dst] = el.pop(src)
    # Рекурсия в детей панелей (commandBar/contextMenu)
    for pk in ('commandBar', 'contextMenu'):
        pv = el.get(pk)
        kids = pv if isinstance(pv, list) else (pv.get('children') if isinstance(pv, dict) else None)
        if isinstance(kids, list):
            for child in kids:
                _normalize_synonyms(child)
    if isinstance(el.get('children'), list):
        for child in el['children']:
            _normalize_synonyms(child)
    if isinstance(el.get('columns'), list):
        for child in el['columns']:
            _normalize_synonyms(child)


def _dlist_has_explicit_key(attr_node):
    """Явный ключ набора (FieldValue/RowKey/RowNumber) у списка без основной таблицы: ссылки в строке
    нет — нет и DefaultPicture. Признак берётся из XML реквизита (Settings/KeyType, Settings/MainTable)."""
    kt = attr_node.find("f:Settings/f:KeyType", NS)
    v = (kt.text or '').strip() if kt is not None else ''
    if v == '' or v.lower() == 'auto':
        return False
    return attr_node.find("f:Settings/f:MainTable", NS) is None


def _apply_dlist_table_heuristic(el, list_name, has_main_table, has_key_type=False):
    if not isinstance(el, dict):
        return
    if el.get('table') is not None and str(el.get('path', '')).lower() == list_name.lower():
        # Маркер дин-список-таблицы → emit_table эмитит блок свойств
        el['_dynList'] = True
        if 'tableAutofill' not in el:
            el['tableAutofill'] = False
        if 'commandBarLocation' not in el:
            el['commandBarLocation'] = 'None'
        # RowPictureDataPath: умный дефолт <Список>.DefaultPicture, если ключ ОТСУТСТВУЕТ.
        # Декомпилятор опускает при rpdp == smart-default; реальное отсутствие → ""-маркер (не
        # перезатирается). Гейт has_main_table снят: дин-список без mainTable тоже несёт RowPictureDataPath.
        # Но не при явном keyType: строка без ссылки, DefaultPicture платформа отвергает («Неверный путь
        # к данным»); в корпусе у таких списков RowPictureDataPath нет ни разу.
        if 'rowPictureDataPath' not in el and not has_key_type:
            el['rowPictureDataPath'] = f'{list_name}.DefaultPicture'
    if isinstance(el.get('children'), list):
        for child in el['children']:
            _apply_dlist_table_heuristic(child, list_name, has_main_table, has_key_type)


# Ключи типов — в порядке form-compile (ключ-свойство проверяется после типа, у которого он свойство)
ELEMENT_KEYS = list(TYPE_KEYS)


# ── 6. Find element by name recursively ─────────────────────

def find_element(start_node, target_name):
    for child in start_node:
        if not isinstance(child.tag, str):
            continue
        child_name = child.get("name")
        if child_name == target_name:
            return child
        ci = child.find("f:ChildItems", NS)
        if ci is not None:
            found = find_element(ci, target_name)
            if found is not None:
                return found
    return None


# ── 7. Detect indent level of a container's children ────────

def get_child_indent(container):
    for child_node in container:
        if not isinstance(child_node.tag, str):
            # text nodes - check preceding/following text
            pass
    # Check text content of container (tail/text)
    for i, child in enumerate(container):
        # Check text before this child
        if i == 0:
            txt = container.text
        else:
            txt = container[i - 1].tail
        if txt:
            m = re.search(r'\n(\t+)$', txt)
            if m:
                return m.group(1)

    # Fallback: count depth from root
    depth = 0
    current = container
    while current is not None:
        parent = current.getparent()
        if parent is None:
            break
        depth += 1
        current = parent
    return "\t" * (depth + 1)


# ── 8. Insert node into container ───────────────────────────

def insert_into_container(container, new_node, after_name, child_indent):
    ref_idx = None

    if after_name:
        # Find the after-element
        after_elem = None
        for i, child in enumerate(container):
            if isinstance(child.tag, str) and child.get("name") == after_name:
                after_elem = child
                ref_idx = i + 1
                break
        if after_elem is None:
            print(f"[WARN] after='{after_name}' not found in target container, appending at end")

    children = list(container)
    if ref_idx is not None:
        # Insert after the after-element
        if ref_idx < len(children):
            children[ref_idx - 1].tail = "\n" + child_indent
            children[ref_idx - 1].addnext(new_node)
            new_node.tail = "\n" + child_indent
        else:
            # Append at end
            if len(children) > 0:
                children[-1].tail = "\n" + child_indent
            container.append(new_node)
            parent_indent = child_indent[:-1] if len(child_indent) > 1 else ""
            new_node.tail = "\n" + parent_indent
    else:
        # Append at end
        if len(children) > 0:
            # Insert before trailing whitespace (append after last child)
            children[-1].tail = "\n" + child_indent
            container.append(new_node)
            parent_indent = child_indent[:-1] if len(child_indent) > 1 else ""
            new_node.tail = "\n" + parent_indent
        else:
            # Container is empty
            container.text = "\n" + child_indent
            container.append(new_node)
            parent_indent = child_indent[:-1] if len(child_indent) > 1 else ""
            new_node.tail = "\n" + parent_indent


# ── 9. Generate fragment, parse, import nodes ────────────────

def parse_fragment(xml_text):
    frag_parser = etree.XMLParser(remove_blank_text=False)
    frag_doc = etree.fromstring(xml_text.encode("utf-8"), frag_parser)
    return frag_doc


def import_element_nodes(frag_root):
    nodes = []
    for child in frag_root:
        if isinstance(child.tag, str):
            nodes.append(child)
    return nodes


# ── 9c. Помощники операций над деревом элементов ────────────

def fail(msg):
    print(f"[ERROR] {msg}")
    sys.exit(1)


def _is_el(n):
    return isinstance(n.tag, str)


def get_next_element_sibling(n):
    s = n.getnext()
    while s is not None and not _is_el(s):
        s = s.getnext()
    return s


def get_first_element_child(n):
    for c in n:
        if _is_el(c):
            return c
    return None


def get_container_label(c):
    if c is root:
        return "корень формы"
    return c.get("name")


def _ws_before(node):
    """Пробельный текст перед узлом: tail предыдущего соседа или text родителя."""
    prev = node.getprevious()
    return prev.tail if prev is not None else node.getparent().text


def _set_ws_before(node, value):
    prev = node.getprevious()
    if prev is not None:
        prev.tail = value
    else:
        node.getparent().text = value


def _is_ws(s):
    return s is not None and s.strip() == "" and "\n" in s


# Вставка узла в контейнер: перед ref или в конец. Перевод строки с отступом идёт перед каждым
# дочерним узлом, у пустого контейнера — ещё и закрывающий с отступом родителя.
def insert_node_at(container, node, ref, indent):
    if ref is not None:
        node.tail = "\n" + indent
        ref.addprevious(node)
        return
    kids = list(container)
    last = kids[-1] if kids else None
    closing = last.tail if last is not None else container.text
    if _is_ws(closing):
        if last is not None:
            last.tail = "\n" + indent
        else:
            container.text = "\n" + indent
        container.append(node)
        node.tail = closing
    else:
        if last is not None:
            last.tail = "\n" + indent
        else:
            container.text = "\n" + indent
        container.append(node)
        parent_indent = indent[:-1] if len(indent) > 0 else ""
        node.tail = "\n" + parent_indent


# Дочерний узел элемента — на его каноническое место (см. 9b). Неизвестный тег — в конец.
def insert_child_canonical(parent, child):
    rank = get_child_rank(local_name(parent), local_name(child))
    ref = None
    if rank >= 0:
        for c in parent:
            if not _is_el(c):
                continue
            if get_child_rank(local_name(parent), local_name(c)) > rank:
                ref = c
                break
    insert_node_at(parent, child, ref, get_child_indent(parent))


# Узел вместе с переводом строки перед ним (как в PS: остаётся перевод строки после узла).
def remove_node_with_ws(node):
    parent = node.getparent()
    _set_ws_before(node, node.tail)
    node.tail = None
    parent.remove(node)


# Пустой ChildItems платформа не пишет никогда: у группы без элементов тега просто нет.
def remove_if_empty_child_items(ci):
    global root_ci
    if get_first_element_child(ci) is not None:
        return
    remove_node_with_ws(ci)
    if ci is root_ci:
        root_ci = None


ROOT_AFTER_CHILD_ITEMS = ['Attributes', 'Parameters', 'Commands', 'CommandInterface', 'ConditionalAppearance', 'BaseForm']


def get_or_create_child_items(container):
    global root_ci
    ci = container.find("f:ChildItems", NS)
    if ci is not None:
        return ci
    ci = etree.Element(f"{{{FORM_NS}}}ChildItems")
    if container is root:
        # ChildItems формы — после Events или AutoCommandBar, иначе перед первой из следующих секций
        insert_after = root.find("f:Events", NS)
        if insert_after is None:
            insert_after = root.find("f:AutoCommandBar", NS)
        ref = None
        if insert_after is not None:
            ref = get_next_element_sibling(insert_after)
        else:
            for c in root:
                if _is_el(c) and local_name(c) in ROOT_AFTER_CHILD_ITEMS:
                    ref = c
                    break
        insert_node_at(root, ci, ref, "\t")
        root_ci = ci
    else:
        insert_child_canonical(container, ci)
    return ci


def get_node_indent(node):
    ws = _ws_before(node)
    if _is_ws(ws):
        m = re.search(r'\n(\t*)$', ws)
        if m:
            return m.group(1)
    return ""


# Сдвиг отступов поддерева при смене глубины: каждый перевод строки внутри узла начинается с отступа
# старого места — меняем этот префикс на новый.
def set_subtree_indent(node, old_indent, new_indent):
    if old_indent == new_indent:
        return

    def fix(s):
        if s is None:
            return s
        m = re.match(r'^(\r?\n)(\t*)$', s)
        if m and m.group(2).startswith(old_indent):
            return m.group(1) + new_indent + m.group(2)[len(old_indent):]
        return s

    node.text = fix(node.text)
    for d in node.iterdescendants():
        d.tail = fix(d.tail)
        if _is_el(d):
            d.text = fix(d.text)


# Элемент формы по имени: дерево ChildItems и командная панель формы (с кнопками). BaseForm,
# реквизиты и команды не просматриваются. Имена в 1С регистронезависимы.
def find_form_element(name):
    target = name.lower()
    scopes = []
    if root_ci is not None:
        scopes.append(root_ci)
    acb_node = root.find("f:AutoCommandBar", NS)
    if acb_node is not None:
        if (acb_node.get("name") or "").lower() == target:
            return acb_node
        scopes.append(acb_node)
    # Элементы — узлы ChildItems и служебные узлы элемента (для внятного отказа); <Event name=…> и
    # прочие именованные свойства — не элементы.
    for s in scopes:
        for n in s.iterdescendants():
            if not _is_el(n) or n.get("name") is None:
                continue
            if etree.QName(n.tag).namespace != FORM_NS or n.get("name").lower() != target:
                continue
            if local_name(n.getparent()) == 'ChildItems' or local_name(n) in COMPANION_TAGS:
                return n
    return None


def get_nearest_table(node, inclusive):
    cur = node if inclusive else node.getparent()
    while cur is not None:
        if local_name(cur) == "Table":
            return cur
        cur = cur.getparent()
    return None


def is_inside(node, anc):
    cur = node
    while cur is not None:
        if cur is anc:
            return True
        cur = cur.getparent()
    return False


# Позиция операции: контейнер + узел, перед которым вставлять (None — в конец).
# after/before — контейнер якоря; into — в конец (first — в начало); first без into — начало формы.
def resolve_position(op, ctx, required):
    after = op.get("after")
    before = op.get("before")
    into = op.get("into")
    first = to_dsl_bool(op.get('first'), f"{ctx}: first", False)
    if after and before:
        fail(f"{ctx}: укажи что-то одно — after или before")
    anchor_name = str(after) if after else (str(before) if before else None)
    if first and anchor_name:
        fail(f"{ctx}: first — это начало контейнера, вместе с after/before не задаётся")
    into_el = None
    if into:
        into_el = find_form_element(str(into))
        if into_el is None:
            fail(f"{ctx}: контейнер '{into}' не найден в форме")
    if anchor_name:
        anchor = find_form_element(anchor_name)
        if anchor is None:
            fail(f"{ctx}: элемент '{anchor_name}' не найден в форме")
        ci = anchor.getparent()
        if local_name(ci) != "ChildItems":
            fail(f"{ctx}: '{anchor_name}' — служебный узел ({local_name(anchor)}), рядом с ним ставить нельзя")
        container = ci.getparent()
        if into_el is not None and into_el is not container:
            fail(f"{ctx}: '{anchor_name}' лежит в '{get_container_label(container)}', а не в '{into}'")
        if after:
            return {"Container": container, "Ref": get_next_element_sibling(anchor), "Anchor": anchor,
                    "Desc": f"{get_container_label(container)}, после {anchor_name}"}
        return {"Container": container, "Ref": anchor, "Anchor": anchor,
                "Desc": f"{get_container_label(container)}, перед {anchor_name}"}
    if into_el is None and first:
        into_el = root
    if into_el is not None:
        ref = None
        if first:
            ci = into_el.find("f:ChildItems", NS)
            if ci is not None:
                ref = get_first_element_child(ci)
        where = "первым" if first else "в конец"
        return {"Container": into_el, "Ref": ref, "Anchor": None, "Desc": f"{get_container_label(into_el)}, {where}"}
    if required:
        fail(f"{ctx}: не указано, куда — нужен after, before или into")
    return None


CONTAINER_TAGS = ['UsualGroup', 'Page', 'Pages', 'Table', 'ColumnGroup', 'CommandBar', 'AutoCommandBar', 'ButtonGroup', 'Popup', 'ContextMenu']
BAR_TAGS = ['CommandBar', 'AutoCommandBar', 'ButtonGroup', 'Popup', 'ContextMenu']
BAR_ITEM_TAGS = ['Button', 'ButtonGroup', 'Popup']
ADDITION_TAGS = ['SearchStringAddition', 'ViewStatusAddition', 'SearchControlAddition']
TABLE_ITEM_TAGS = ['InputField', 'CheckBoxField', 'LabelField', 'PictureField', 'ColumnGroup']
COMPANION_TAGS = ['ContextMenu', 'ExtendedTooltip', 'AutoCommandBar', 'SearchStringAddition', 'ViewStatusAddition', 'SearchControlAddition']
DSL_TAG_MAP = {
    "radio": "RadioButtonField", "columnGroup": "ColumnGroup", "buttonGroup": "ButtonGroup",
    "searchString": "SearchStringAddition", "viewStatus": "ViewStatusAddition", "searchControl": "SearchControlAddition",
    "spreadsheet": "SpreadSheetDocumentField", "html": "HTMLDocumentField", "textDoc": "TextDocumentField",
    "formattedDoc": "FormattedDocumentField", "progressBar": "ProgressBarField", "trackBar": "TrackBarField",
    "chart": "ChartField", "ganttChart": "GanttChartField", "graphicalSchema": "GraphicalSchemaField",
    "planner": "PlannerField", "periodField": "PeriodField", "dendrogram": "DendrogramField",
    "group": "UsualGroup", "input": "InputField", "check": "CheckBoxField", "label": "LabelDecoration",
    "labelField": "LabelField", "table": "Table", "pages": "Pages", "page": "Page", "button": "Button",
    "picture": "PictureDecoration", "picField": "PictureField", "calendar": "CalendarField", "cmdBar": "CommandBar", "popup": "Popup",
}
DSL_TAG_MAP_LC = {k.lower(): v for k, v in DSL_TAG_MAP.items()}


# Может ли элемент типа nt лечь в container. node — переносимый узел (у добавления None).
def assert_placement(nt, name, node, container, ctx):
    is_root = container is root
    ct = "Form" if is_root else local_name(container)
    cl = get_container_label(container)
    if not is_root and ct not in CONTAINER_TAGS:
        fail(f"{ctx}: '{cl}' ({ct}) не контейнер — в него нельзя положить элемент")
    if node is not None and is_inside(container, node):
        fail(f"{ctx}: '{name}' нельзя перенести внутрь самого себя — '{cl}' лежит внутри '{name}'")
    if nt == 'Page' and ct != 'Pages':
        fail(f"{ctx}: страница '{name}' может лежать только в группе страниц (Pages), а '{cl}' — {ct}")
    if ct == 'Pages' and nt != 'Page':
        fail(f"{ctx}: в группе страниц '{cl}' лежат только страницы (Page), а '{name}' — {nt}")
    if ct in BAR_TAGS and nt not in BAR_ITEM_TAGS and nt not in ADDITION_TAGS:
        fail(f"{ctx}: в командной панели '{cl}' лежат только кнопки, группы кнопок, подменю и дополнения таблицы, а '{name}' — {nt}")
    # Группа кнопок и подменю — только внутри командной панели, меню, подменю или группы кнопок (по корпусу)
    if nt in ('ButtonGroup', 'Popup') and ct not in BAR_TAGS:
        fail(f"{ctx}: '{name}' ({nt}) лежит только в командной панели, контекстном меню, подменю или группе кнопок, а '{cl}' — {ct}")
    if nt == 'ColumnGroup' and get_nearest_table(container, True) is None:
        fail(f"{ctx}: группа колонок '{name}' может лежать только внутри таблицы")
    # Колонки таблицы — только поля и группы колонок (по корпусу других типов там нет);
    # командная панель и контекстное меню таблицы — свои правила выше.
    in_table = None if is_root else get_nearest_table(container, True)
    if in_table is not None and ct not in BAR_TAGS and nt not in TABLE_ITEM_TAGS:
        fail(f"{ctx}: в таблице '{in_table.get('name')}' лежат только колонки (поля и группы колонок), а '{name}' — {nt}")
    # Граница таблицы: колонки и поля табличной части привязаны к своей таблице. Кнопки — нет
    # (стандартная команда таблицы законно стоит и в командной панели формы).
    if node is not None and nt not in BAR_ITEM_TAGS:
        frm = get_nearest_table(node, False)
        to = None if is_root else get_nearest_table(container, True)
        if frm is not to:
            if frm is not None:
                fail(f"{ctx}: '{name}' принадлежит таблице '{frm.get('name')}' — вынести его за её пределы или в другую таблицу нельзя")
            fail(f"{ctx}: '{name}' не принадлежит таблице — внутрь таблицы '{to.get('name')}' его перенести нельзя")


def assert_op_keys(op, allowed, ctx):
    allowed_lc = [a.lower() for a in allowed]
    for k in op:
        if k.lower() not in allowed_lc:
            fail(f"{ctx}: неизвестный ключ '{k}'; допустимы: {', '.join(allowed)}")


def _names_of(v):
    items = v if isinstance(v, list) else [v]
    return [str(x) for x in items if x is not None and str(x) != ""]


# --- Добавление ---

chain_node = None
default_pos = None
op_log = []
added_count = 0
moved_count = 0
changed_count = 0


def invoke_add(op, type_key, idx):
    global chain_node, default_pos, added_count
    name = get_element_name(op, type_key)
    ctx = f"elements[{idx}] {type_key} '{name}'"
    # Имя уже есть в форме — на момент этой операции (удалённое раньше в списке — свободно)
    existing = find_form_element(name)
    if existing is not None:
        print(f"[ERROR] Element '{name}' already exists in form (id={existing.get('id')}) — element names must be unique")
        sys.exit(1)
    pos = resolve_position(op, ctx, False)
    if pos is None:
        # Без своей позиции — как раньше: верхние into/after, следующие встают за предыдущим.
        if chain_node is not None:
            c = chain_node.getparent().getparent()
            pos = {"Container": c, "Ref": get_next_element_sibling(chain_node), "Anchor": None,
                   "Desc": f"{get_container_label(c)}, после {chain_node.get('name')}"}
        else:
            if default_pos is None:
                default_pos = resolve_position(defn, "elements (верхние into/after)", False)
                if default_pos is None:
                    default_pos = {"Container": root, "Ref": None, "Anchor": None, "Desc": "корень формы, в конец"}
            pos = default_pos
        chained = True
    else:
        chained = False
    assert_placement(DSL_TAG_MAP[type_key], name, None, pos["Container"], ctx)

    # Эмиттеру — копия элемента без ключей позиции (это не свойства элемента)
    el = ci_json({k: v for k, v in op.items() if k.lower() not in ('into', 'after', 'before', 'first')})
    _normalize_synonyms(el)
    # Таблица динамического списка получает поведение списка, как в form-compile
    for a in root.findall("f:Attributes/f:Attribute", NS):
        t = a.find("f:Type/v8:Type", NS)
        if t is not None and (t.text or "").strip() == 'cfg:DynamicList':
            _apply_dlist_table_heuristic(el, a.get('name'), True, _dlist_has_explicit_key(a))
    # Пул имён эмиттера — имена элементов формы на момент операции (без узлов событий)
    _seen_element_names.clear()
    for sc in get_element_scopes():
        for n in sc.iterdescendants():
            if _is_el(n) and n.get("name") is not None and etree.QName(n.tag).namespace == FORM_NS and \
                    (local_name(n.getparent()) == 'ChildItems' or local_name(n) in COMPANION_TAGS):
                _seen_element_names.add(n.get("name").lower())
    _current_table_name['name'] = None
    # Дополнение таблицы: источник — source или таблица, внутри которой оно лежит
    if DSL_TAG_MAP[type_key] in ADDITION_TAGS:
        if el.get('source'):
            src = find_form_element(str(el['source']))
            if src is None or local_name(src) != 'Table':
                fail(f"{ctx}: source '{el['source']}' — нет такой таблицы в форме")
            el['source'] = src.get('name')
        else:
            tbl = None if pos["Container"] is root else get_nearest_table(pos["Container"], True)
            if tbl is None:
                fail(f"{ctx}: укажите source — таблицу, к которой относится дополнение")
            _current_table_name['name'] = tbl.get('name')

    ci = get_or_create_child_items(pos["Container"])
    indent = get_child_indent(ci)
    # Внутри командной панели, меню, подменю или группы кнопок кнопка — кнопка панели
    in_bar = False
    cur = pos["Container"]
    while cur is not None:
        if _is_el(cur) and local_name(cur) in BAR_TAGS:
            in_bar = True
            break
        cur = cur.getparent()
    # Обработчики элементов внутри таблицы — в область этой таблицы
    tbl = None if pos["Container"] is root else get_nearest_table(pos["Container"], True)
    _handler_table['name'] = tbl.get('name') if tbl is not None else ''
    xml_lines.clear()
    X(f"<_F {ALL_NS_DECL}>")
    emit_element(xml_lines, el, indent, in_bar)
    X("</_F>")
    _handler_table['name'] = ''
    node = import_element_nodes(parse_fragment(sort_element_tag_order(normalize_enum_tags("\n".join(xml_lines)))))[0]
    insert_node_at(ci, node, pos["Ref"], indent)
    if chained:
        chain_node = node

    path_str = f" -> {op['path']}" if op.get("path") else ""
    evt_names = [e.get('name') for e in node.findall("f:Events/f:Event", NS)]
    evt_str = " {" + ", ".join(evt_names) + "}" if evt_names else ""
    op_log.append(f"  + [{local_name(node)}] {name}{path_str}{evt_str} → {pos['Desc']}")
    added_count += 1


# --- Командная панель формы (autoCmdBar, как в form-compile) ---

# Кнопки из children — в командную панель формы (в конец, по порядку); autofill и horizontalAlign — её свойства.
def invoke_auto_cmd_bar(op, idx):
    global changed_count, obj_type
    ctx = f"elements[{idx}] autoCmdBar"
    acb_node = root.find("f:AutoCommandBar", NS)
    if acb_node is None:
        fail(f"{ctx}: у формы нет командной панели")
    assert_op_keys(op, ['autoCmdBar', 'children', 'autofill', 'horizontalAlign', 'displayImportance'], ctx)
    if 'autofill' in op:
        if op.get('autofill') is None:
            fail(f"{ctx}: autofill — true или false")
        af = to_dsl_bool(op.get('autofill'), f"{ctx}: autofill", False)
        set_value_tag(acb_node, 'Autofill', 'true' if af else 'false')
        op_log.append(f"  * {acb_node.get('name')}: autofill={'true' if af else 'false'} → Autofill")
        changed_count += 1
    if op.get('horizontalAlign'):
        set_simple_tag(acb_node, 'HorizontalAlign', str(op['horizontalAlign']))
        op_log.append(f"  * {acb_node.get('name')}: horizontalAlign={op['horizontalAlign']} → HorizontalAlign")
        changed_count += 1
    if 'displayImportance' in op:
        di_v = op.get('displayImportance')
        if di_v is None or str(di_v) == '':
            if 'DisplayImportance' in acb_node.attrib:
                del acb_node.attrib['DisplayImportance']
                op_log.append(f"  * {acb_node.get('name')}: displayImportance сброшено")
                changed_count += 1
            else:
                op_log.append(f"  = {acb_node.get('name')}: displayImportance — уже по умолчанию")
        else:
            obj_type = 'AutoCommandBar'
            di_norm = normalize_enum_value('DisplayImportance', resolve_enum_input_synonym('AutoCommandBar', 'DisplayImportance', str(di_v)))
            acb_node.set('DisplayImportance', di_norm)
            op_log.append(f"  * {acb_node.get('name')}: displayImportance={di_norm} → DisplayImportance")
            changed_count += 1
    children = op.get('children')
    for child in (children if isinstance(children, list) else [children]):
        if child is None:
            continue
        if not isinstance(child, dict):
            fail(f"{ctx}: в children — не элемент (нужна кнопка, группа кнопок или подменю)")
        for pk in ('into', 'after', 'before', 'first'):
            if any(k.lower() == pk for k in child):
                fail(f"{ctx}: у кнопок в children нет позиции — они встают в конец панели по порядку; для места укажите кнопку отдельным элементом с into и after/before")
        normalize_element_type_synonyms(child)
        tk = next((k for k in ELEMENT_KEYS if k in child), None)
        if tk is None:
            fail(f"{ctx}: в children — не элемент (нужна кнопка, группа кнопок или подменю)")
        c = ci_json(dict(child))
        c['into'] = acb_node.get('name')
        invoke_add(c, tk, idx)


# --- Перенос ---

def invoke_move(op, idx):
    global moved_count
    ctx = f"elements[{idx}] move"
    assert_op_keys(op, ['move', 'after', 'before', 'into', 'first'], ctx)
    names = _names_of(op.get("move"))
    if not names:
        fail(f"{ctx}: укажи имя элемента или список имён")
    nodes = []
    seen = set()
    for n in names:
        if n.lower() in seen:
            fail(f"{ctx}: '{n}' указан дважды")
        seen.add(n.lower())
        node = find_form_element(n)
        if node is None:
            fail(f"{ctx}: элемент '{n}' не найден в форме")
        if local_name(node.getparent()) != 'ChildItems' or local_name(node) in COMPANION_TAGS:
            fail(f"{ctx}: '{n}' — служебный узел ({local_name(node)}) своего элемента, переносится только вместе с ним")
        nodes.append(node)
    pos = resolve_position(op, ctx, True)
    for node in nodes:
        if node is pos["Anchor"]:
            fail(f"{ctx}: '{node.get('name')}' не может быть якорем собственного переноса")
        assert_placement(local_name(node), node.get('name'), node, pos["Container"], ctx)

    ref = pos["Ref"]
    desc = pos["Desc"]
    prev = None
    for node in nodes:
        name = node.get('name')
        if prev is not None:
            ref = get_next_element_sibling(prev)
            desc = f"{get_container_label(pos['Container'])}, после {prev.get('name')}"
        from_ci = node.getparent()
        target_ci = pos["Container"].find("f:ChildItems", NS)
        if from_ci is target_ci and (ref is node or ref is get_next_element_sibling(node)):
            op_log.append(f"  = {name}: уже на месте ({desc})")
            prev = node
            continue
        from_label = get_container_label(from_ci.getparent())
        # Отступ цели — до отцепления: если узел был в ней единственным, после отцепления
        # первым пробельным узлом окажется закрывающий с отступом родителя.
        new_indent = get_child_indent(target_ci) if target_ci is not None else None
        old_indent = get_node_indent(node)
        remove_node_with_ws(node)
        ci = get_or_create_child_items(pos["Container"])
        if new_indent is None:
            new_indent = get_child_indent(ci)
        insert_node_at(ci, node, ref, new_indent)
        set_subtree_indent(node, old_indent, new_indent)
        if from_ci is not ci:
            remove_if_empty_child_items(from_ci)
        op_log.append(f"  ~ {name}: {from_label} → {desc}")
        moved_count += 1
        prev = node


# --- Изменение свойств ---

# Умолчания платформы: в корпусе эти теги встречаются только с противоположным значением —
# значение по умолчанию платформа не пишет, и set его не пишет, а убирает тег.
TAG_DEFAULTS = {
    'Visible': 'true', 'Enabled': 'true', 'ReadOnly': 'false', 'ShowTitle': 'true', 'United': 'true', 'Collapsed': 'false',
    'AutoMaxWidth': 'true', 'AutoMaxHeight': 'true', 'Hyperlink': 'false', 'Hiperlink': 'false',
}
# Умолчания перечислений зависят от типа элемента: значение из области, которого в корпусе нет ни
# разу у этого типа (у таблицы TitleLocation=Auto пишется явно — там правило не действует).
ENUM_DEFAULTS = {
    'UsualGroup/Group': 'HorizontalIfPossible', 'Page/Group': 'Vertical', 'ColumnGroup/Group': 'Vertical',
    'UsualGroup/Representation': 'WeakSeparation', 'Button/Representation': 'Auto', 'Popup/Representation': 'Auto',
    'AutoCommandBar/Autofill': 'true',
}


def get_tag_default(nt, tag):
    if tag in TAG_DEFAULTS:
        return TAG_DEFAULTS[tag]
    if f"{nt}/{tag}" in ENUM_DEFAULTS:
        return ENUM_DEFAULTS[f"{nt}/{tag}"]
    if f"{nt}.{tag}" in enum_default_values:
        return enum_default_values[f"{nt}.{tag}"]
    if tag == 'TitleLocation' and nt != 'Table':
        return 'Auto'
    return None


TITLE_LOC_MAP = {'none': 'None', 'left': 'Left', 'right': 'Right', 'top': 'Top', 'bottom': 'Bottom', 'auto': 'Auto'}
# Ключи — словарь form-compile; Tags — кандидаты по типу элемента (у LabelField платформа пишет Hiperlink).
SET_PROPS = {
    'title': {'Tags': ['Title'], 'Kind': 'ml'},
    'tooltip': {'Tags': ['ToolTip'], 'Kind': 'ml'},
    'inputHint': {'Tags': ['InputHint'], 'Kind': 'ml'},
    'visible': {'Tags': ['Visible'], 'Kind': 'bool'},
    'hidden': {'Tags': ['Visible'], 'Kind': 'bool', 'Invert': True},
    'enabled': {'Tags': ['Enabled'], 'Kind': 'bool'},
    'disabled': {'Tags': ['Enabled'], 'Kind': 'bool', 'Invert': True},
    'readOnly': {'Tags': ['ReadOnly'], 'Kind': 'bool'},
    'skipOnInput': {'Tags': ['SkipOnInput'], 'Kind': 'bool'},
    'titleLocation': {'Tags': ['TitleLocation'], 'Kind': 'enum', 'Map': TITLE_LOC_MAP},
    'width': {'Tags': ['Width'], 'Kind': 'num'},
    'height': {'Tags': ['HeightInTableRows', 'Height'], 'Kind': 'num'},
    'maxWidth': {'Tags': ['MaxWidth'], 'Kind': 'num'},
    'maxHeight': {'Tags': ['MaxHeight'], 'Kind': 'num'},
    'autoMaxWidth': {'Tags': ['AutoMaxWidth'], 'Kind': 'bool'},
    'autoMaxHeight': {'Tags': ['AutoMaxHeight'], 'Kind': 'bool'},
    'horizontalStretch': {'Tags': ['HorizontalStretch'], 'Kind': 'bool'},
    'verticalStretch': {'Tags': ['VerticalStretch'], 'Kind': 'bool'},
    'multiLine': {'Tags': ['MultiLine'], 'Kind': 'bool'},
    'passwordMode': {'Tags': ['PasswordMode'], 'Kind': 'bool'},
    'choiceButton': {'Tags': ['ChoiceButton'], 'Kind': 'bool'},
    'clearButton': {'Tags': ['ClearButton'], 'Kind': 'bool'},
    'spinButton': {'Tags': ['SpinButton'], 'Kind': 'bool'},
    'dropListButton': {'Tags': ['DropListButton'], 'Kind': 'bool'},
    'markIncomplete': {'Tags': ['AutoMarkIncomplete'], 'Kind': 'bool'},
    'hyperlink': {'Tags': ['Hyperlink', 'Hiperlink'], 'Kind': 'bool'},
    'group': {'Tags': ['Group'], 'Kind': 'enum', 'Map': {'vertical': 'Vertical', 'horizontal': 'Horizontal', 'horizontalifpossible': 'HorizontalIfPossible', 'alwayshorizontal': 'AlwaysHorizontal', 'alwaysvertical': 'Vertical', 'incell': 'InCell'}},
    'behavior': {'Tags': ['Behavior'], 'Kind': 'enum', 'Map': {'usual': 'Usual', 'collapsible': 'Collapsible', 'popup': 'PopUp'}},
    'collapsed': {'Tags': ['Collapsed'], 'Kind': 'bool'},
    'representation': {'Tags': ['Representation'], 'Kind': 'repr'},
    'showTitle': {'Tags': ['ShowTitle'], 'Kind': 'bool'},
    'united': {'Tags': ['United'], 'Kind': 'bool'},
}
SET_PROPS_LC = {k.lower(): v for k, v in SET_PROPS.items()}
# Значения Representation — свои у каждого типа (по корпусу); ключи — как в form-compile.
REPR_MAPS = {
    'UsualGroup': {'none': 'None', 'normal': 'NormalSeparation', 'weak': 'WeakSeparation', 'strong': 'StrongSeparation'},
    'Table': {'list': 'List', 'tree': 'Tree', 'hierarchicallist': 'HierarchicalList'},
    'Button': {'auto': 'Auto', 'text': 'Text', 'picture': 'Picture', 'pictureandtext': 'PictureAndText'},
    'Popup': {'auto': 'Auto', 'text': 'Text', 'picture': 'Picture', 'pictureandtext': 'PictureAndText'},
    'ButtonGroup': {'auto': 'Auto', 'usual': 'Usual', 'compact': 'Compact'},
}
XML_TAG_TO_DSL = {v: k for k, v in DSL_TAG_MAP.items()}


def get_prop_tag(spec, nt):
    for t in spec['Tags']:
        if get_child_rank(nt, t) >= 0:
            return t
    return None


def get_applicable_set_keys(nt):
    keys = []
    for k, spec in SET_PROPS.items():
        if k in ('hidden', 'disabled'):
            continue
        if get_prop_tag(spec, nt) is not None:
            keys.append(k)
    if get_child_rank(nt, 'Events') >= 0:
        keys.append('on')
    return keys


# Значение перечисления — к виду платформы (как эмиттер: normalize_enum_value по типу элемента)
def get_normalized_enum_value(node, tag, text):
    global obj_type
    if not text or local_name(node) not in enum_scope_types:
        return text
    obj_type = local_name(node)
    return normalize_enum_value(tag, resolve_enum_input_synonym(obj_type, tag, text))


def set_simple_tag(node, tag, text):
    text = get_normalized_enum_value(node, tag, text)
    existing = node.find(f"f:{tag}", NS)
    if existing is not None:
        existing.text = text
        return
    el = etree.Element(f"{{{FORM_NS}}}{tag}")
    el.text = text
    insert_child_canonical(node, el)


# Значение по умолчанию платформа не пишет — и set его не пишет, а убирает тег.
def set_value_tag(node, tag, text):
    text = get_normalized_enum_value(node, tag, text)
    if get_tag_default(local_name(node), tag) == text:
        existing = node.find(f"f:{tag}", NS)
        if existing is not None:
            remove_node_with_ws(existing)
        return
    set_simple_tag(node, tag, text)


def set_ml_tag(node, tag, value):
    indent = get_child_indent(node)
    xml_lines.clear()
    X(f"<_F {ALL_NS_DECL}>")
    X(f"{indent}<{tag}>")
    if isinstance(value, str):
        # Строка меняет только русский текст: переводы на другие языки остаются как были
        items = []
        prev_el = node.find(f"f:{tag}", NS)
        has_ru = False
        if prev_el is not None:
            for it in prev_el.findall("v8:item", NS):
                lang_el = it.find("v8:lang", NS)
                lang = (lang_el.text or "") if lang_el is not None else ""
                if lang == 'ru':
                    items.append(("ru", value))
                    has_ru = True
                else:
                    content_el = it.find("v8:content", NS)
                    items.append((lang, (content_el.text or "") if content_el is not None else ""))
        if not has_ru:
            items = [("ru", value)] + items
    else:
        items = [(k, str(v)) for k, v in value.items()]
    for lang, text in items:
        X(f"{indent}\t<v8:item>")
        X(f"{indent}\t\t<v8:lang>{lang}</v8:lang>")
        X(f"{indent}\t\t<v8:content>{esc_xml_text(text)}</v8:content>")
        X(f"{indent}\t</v8:item>")
    X(f"{indent}</{tag}>")
    X("</_F>")
    new_el = import_element_nodes(parse_fragment("\n".join(xml_lines)))[0]
    existing = node.find(f"f:{tag}", NS)
    if existing is not None:
        # Атрибуты узла (formatted у заголовка надписи) переживают замену текста
        for k, v in existing.attrib.items():
            new_el.set(k, v)
        new_el.tail = existing.tail
        node.replace(existing, new_el)
        return
    if tag == 'Title' and local_name(node) == 'LabelDecoration':
        new_el.set('formatted', 'false')
    insert_child_canonical(node, new_el)


# Узел, перед которым встаёт новое событие: первое существующее с большей позицией (get_event_rank);
# None — в конец. Существующие события не переставляются.
def get_event_insert_ref(events_node, xml_tag, name, call_type):
    r = get_event_rank(xml_tag, name, call_type)
    for e in events_node.findall('f:Event', NS):
        if get_event_rank(xml_tag, e.get('name') or '', e.get('callType') or '') > r:
            return e
    return None


def add_element_events(node, on, handlers, ctx):
    global changed_count
    nt = local_name(node)
    name = node.get('name')
    if get_child_rank(nt, 'Events') < 0:
        fail(f"{ctx}: у {nt} '{name}' событий нет")
    source = ''
    if nt == 'Table':
        dp = node.find("f:DataPath", NS)
        if dp is not None:
            source = get_data_path_source(dp.text or '')
    events = node.find("f:Events", NS)
    for evt in (on if isinstance(on, list) else [on]):
        if not isinstance(evt, dict):
            evt_name = str(evt)
            call_type = ""
            handler = ""
        else:
            evt_name = str(evt.get("event"))
            call_type = normalize_call_type(evt.get("callType"), name, evt_name)
            handler = str(evt.get("handler")) if evt.get("handler") else ""
        evt_name = resolve_event_name(nt, evt_name, f"{ctx} events")
        # В форме расширения обработчик без callType платформа читает как Before и так и пишет
        if not call_type and is_extension:
            call_type = 'Before'
        if not handler:
            hk = next((k for k in (handlers or {}) if str(k).lower() == evt_name.lower() and handlers[k]), None)
            handler = str(handlers[hk]) if hk is not None else get_handler_name(name, evt_name, nt, call_type)
        test_event_pairs([(evt_name, handler, call_type)], nt, name, source)
        tbl = get_nearest_table(node, True)
        register_handler(handler, 'element', nt, evt_name, tbl.get('name') if tbl is not None else '')
        ct_str = f"[{call_type}]" if call_type else ""
        if events is not None:
            dup = None
            for e in events.findall("f:Event", NS):
                if (e.get('name') or "").lower() == evt_name.lower() and (e.get('callType') or "").lower() == call_type.lower():
                    dup = e
                    break
            if dup is not None:
                old = dup.text or ""
                if old.lower() == handler.lower():
                    op_log.append(f"  = {name}: event {evt_name}{ct_str} -> {handler} already bound")
                    continue
                # Другое имя — замена: у события один обработчик (на вид вызова)
                dup.text = handler
                add_unbound_handlers([old])
                op_log.append(f"  ~ {name}: event {evt_name}{ct_str}: {old} -> {handler}")
                changed_count += 1
                continue
        if events is None:
            events = etree.Element(f"{{{FORM_NS}}}Events")
            insert_child_canonical(node, events)
        ev = etree.Element(f"{{{FORM_NS}}}Event")
        ev.set('name', evt_name)
        if call_type:
            ev.set('callType', call_type)
        ev.text = handler
        insert_node_at(events, ev, get_event_insert_ref(events, nt, evt_name, call_type), get_child_indent(events))
        op_log.append(f"  * {name}: event {evt_name}{ct_str} -> {handler}")
        changed_count += 1


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def invoke_set(op, idx):
    global changed_count
    ctx = f"elements[{idx}] set"
    names = _names_of(op.get("set"))
    if not names:
        fail(f"{ctx}: укажи имя элемента или список имён")
    props = [(k, op[k]) for k in op if k.lower() != 'set']
    if not props:
        fail(f"{ctx}: не указано, что менять")
    forbidden = ['name', 'path', 'children', 'columns']
    for n in names:
        node = find_form_element(n)
        if node is None:
            fail(f"{ctx}: элемент '{n}' не найден в форме")
        nt = local_name(node)
        c = f"{ctx} '{n}'"
        probe_props = {}
        for key, v in props:
            kl = key.lower()
            if kl == 'handlers':
                if not op.get("on"):
                    fail(f"{c}: handlers задаются вместе с on")
                continue
            if kl == 'on':
                add_element_events(node, v, op.get("handlers"), c)
                continue
            if kl == 'events':
                # Список — имена по конвенции (в расширении вид вызова по умолчанию Before — его ставит add_element_events)
                if isinstance(v, list):
                    add_element_events(node, v, None, c)
                    continue
                if not isinstance(v, dict):
                    fail(f"{c}: events — объект {{ Событие: обработчик }} или список событий")
                # Объект: имя — повесить или заменить, null — снять (без callType — все привязки события)
                on = []
                for e_key, e_val in v.items():
                    ev_name = resolve_event_name(nt, e_key, f"{c} events")
                    if e_val == []:
                        fail(f"{c}: событие {ev_name} — пустой список; чтобы снять обработчик, укажите null")
                    for x in (e_val if isinstance(e_val, list) else [e_val]):
                        is_obj = isinstance(x, dict)
                        h = ('' if x.get('handler') is None else str(x.get('handler'))) if is_obj else ('' if x is None else str(x))
                        ct = normalize_call_type(x.get('callType'), n, ev_name) if is_obj else ''
                        if h:
                            on.append({'event': ev_name, 'handler': h, 'callType': ct})
                            continue
                        ct_str = f"[{ct}]" if ct else ""
                        hits = remove_event_bindings(node, ev_name, ct)
                        if not hits:
                            fail(f"{c}: событие {ev_name}{ct_str} у '{n}' не обрабатывается — снимать нечего")
                        for hit in hits:
                            hc = hit.get('callType') or ''
                            hc_str = f"[{hc}]" if hc else ""
                            op_log.append(f"  - {n}: event {ev_name}{hc_str} -> {hit.text or ''}")
                            changed_count += 1
                        add_unbound_handlers([hit.text or '' for hit in hits])
                if on:
                    add_element_events(node, on, None, c)
                continue
            if kl in forbidden or (kl == (XML_TAG_TO_DSL.get(nt) or '').lower() and kl != 'group'):
                fail(f"{c}: '{key}' через set не меняется (имя и привязку не трогаем — на них ссылаются модуль и расширения; состав — через move)")
            if kl in ('into', 'after', 'before', 'first'):
                fail(f"{c}: '{key}' — место элемента меняет move, не set")
            if kl not in SET_PROPS_LC:
                # Остальные ключи элемента — как в form-compile, через общий эмиттер
                probe_props[key] = v
                continue
            spec = SET_PROPS_LC[kl]
            tag = get_prop_tag(spec, nt)
            if tag is None:
                fail(f"{c}: свойство '{key}' к {nt} не применимо; доступно: {', '.join(get_applicable_set_keys(nt))} и остальные ключи элемента из form-compile")
            if v is None:
                existing = node.find(f"f:{tag}", NS)
                if existing is not None:
                    remove_node_with_ws(existing)
                op_log.append(f"  * {n}: {key} сброшено")
                changed_count += 1
                continue
            kind = spec['Kind']
            if kind == 'ml':
                ml_ok = isinstance(v, str) or (isinstance(v, dict) and len(v) > 0 and all(isinstance(x, str) for x in v.values()))
                if not ml_ok:
                    fail(f"{c}: {key} — строка или объект {{ru, en, ...}} со строковыми значениями")
                set_ml_tag(node, tag, v)
                shown = v if isinstance(v, str) else " ".join(f"{k2}:{v2}" for k2, v2 in v.items())
                op_log.append(f"  * {n}: {key}=\"{shown}\" → {tag}")
            elif kind == 'bool':
                v = to_dsl_bool(v, f"{c}: {key}", False)
                orig = 'true' if v else 'false'
                if spec.get('Invert'):
                    v = not v
                text = 'true' if v else 'false'
                set_value_tag(node, tag, text)
                op_log.append(f"  * {n}: {key}={orig} → {tag}={text}")
            elif kind == 'num':
                if not _is_num(v) or isinstance(v, float) or v < 0:
                    fail(f"{c}: {key} — целое неотрицательное число")
                set_simple_tag(node, tag, str(v))
                op_log.append(f"  * {n}: {key}={v} → {tag}={v}")
            elif kind == 'enum':
                mapped = spec['Map'].get(str(v).lower())
                if not mapped:
                    fail(f"{c}: {key}='{v}' — допустимо: {', '.join(sorted(spec['Map'].keys()))}")
                set_value_tag(node, tag, mapped)
                op_log.append(f"  * {n}: {key}={v} → {tag}={mapped}")
            elif kind == 'repr':
                rmap = REPR_MAPS.get(nt)
                if rmap is None:
                    fail(f"{c}: свойство '{key}' к {nt} не применимо; доступно: {', '.join(get_applicable_set_keys(nt))} и остальные ключи элемента из form-compile")
                text = rmap.get(resolve_enum_input_synonym(nt, 'Representation', str(v)).lower())
                if not text:
                    fail(f"{c}: representation='{v}' — допустимо: {', '.join(sorted(rmap.keys()))}")
                set_value_tag(node, tag, text)
                op_log.append(f"  * {n}: {key}={v} → {tag}={text}")
            changed_count += 1
        if probe_props:
            # Контекст пробы — все свойства операции: от них зависит, как эмиттер пишет остальные
            pp_lc = {k.lower() for k in probe_props}
            context = {k: v for k, v in props
                       if k.lower() not in ('on', 'handlers', 'events') and v is not None and k.lower() not in pp_lc}
            invoke_set_by_emitter(node, probe_props, context, op, c)


# --- set: ключи элемента вне таблицы выше — через общий эмиттер form-compile ---
# Элемент эмитится без свойства и с ним; что различается, то свойство и пишет в XML. Так set знает
# все ключи form-compile и пишет их ровно так же, как при создании формы.

PROBE_TYPE_VALUES = {'group': 'vertical', 'columnGroup': 'vertical'}


def invoke_set_probe(node, props):
    global next_elem_id
    nt = local_name(node)
    dsl = XML_TAG_TO_DSL[nt]
    name = node.get('name')
    h = {dsl: PROBE_TYPE_VALUES.get(dsl, name), 'name': name}
    dp = node.find("f:DataPath", NS)
    if dp is not None:
        h['path'] = dp.text or ''
    for k, v in props.items():
        h[k] = v
    el = ci_json(json.loads(json.dumps(h, ensure_ascii=False)))
    _normalize_synonyms(el)
    for a in root.findall("f:Attributes/f:Attribute", NS):
        t = a.find("f:Type/v8:Type", NS)
        if t is not None and (t.text or "").strip() == 'cfg:DynamicList':
            _apply_dlist_table_heuristic(el, a.get('name'), True, _dlist_has_explicit_key(a))
    save_id = next_elem_id
    _seen_element_names.clear()
    tbl = get_nearest_table(node, False)
    _current_table_name['name'] = tbl.get('name') if tbl is not None else None
    in_bar = False
    cur = node.getparent()
    while cur is not None:
        if _is_el(cur) and local_name(cur) in BAR_TAGS:
            in_bar = True
            break
        cur = cur.getparent()
    xml_lines.clear()
    X(f"<_F {ALL_NS_DECL}>")
    buf = io.StringIO()
    probe_failed = False
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            emit_element(xml_lines, el, get_node_indent(node), in_bar)
    except SystemExit:
        probe_failed = True
    if probe_failed:
        msg = buf.getvalue().strip()
        if msg:
            print(msg, file=sys.stderr)
        sys.exit(1)
    X("</_F>")
    next_elem_id = save_id
    frag = parse_fragment(sort_element_tag_order(normalize_enum_tags("\n".join(xml_lines), '', True)))
    pe = next((ch for ch in frag if isinstance(ch.tag, str)), None)
    return {'El': pe, 'Messages': [l for l in buf.getvalue().splitlines() if l.strip()]}


def _probe_text(ch):
    t = etree.tostring(ch, encoding='unicode', with_tail=False)
    return re.sub(r'\s+', ' ', re.sub(r' id="-?\d+"', '', t))


# Свойства узла: дочерние теги (без состава и событий) и атрибуты; спутники (меню, подсказка,
# панель) — отдельно, их свойства сравниваются так же.
def get_probe_parts(e):
    tags, comps, attrs = {}, {}, {}
    for ch in e:
        if not _is_el(ch):
            continue
        ln = local_name(ch)
        if ln == 'Events':
            continue
        if ln == 'ChildItems':
            comps['#items'] = _probe_text(ch)
            continue
        if ln in COMPANION_TAGS and ch.get('name') is not None:
            comps[ln] = ch
            continue
        tags[ln] = tags.get(ln, '') + _probe_text(ch)
    for a, v in e.attrib.items():
        if a not in ('name', 'id'):
            attrs[a] = v
    return {'Tags': tags, 'Comps': comps, 'Attrs': attrs}


def get_probe_diff(b, p):
    pb, pp = get_probe_parts(b), get_probe_parts(p)
    d = {'Tags': [], 'Attrs': [], 'Comps': [], 'Items': False}
    for t in list(dict.fromkeys(list(pb['Tags']) + list(pp['Tags']))):
        if pb['Tags'].get(t) != pp['Tags'].get(t):
            d['Tags'].append(t)
    for a in sorted(set(pb['Attrs']) | set(pp['Attrs'])):
        if pb['Attrs'].get(a) != pp['Attrs'].get(a):
            d['Attrs'].append(a)
    if pb['Comps'].get('#items') != pp['Comps'].get('#items'):
        d['Items'] = True
    for cn in sorted(k for k in pp['Comps'] if k != '#items'):
        if pb['Comps'].get(cn) is None:
            continue
        sub = get_probe_diff(pb['Comps'][cn], pp['Comps'][cn])
        # Состав спутника (кнопки меню, панели) — тоже состав
        if sub['Items']:
            d['Items'] = True
        if test_probe_diff(sub):
            d['Comps'].append({'Tag': cn, 'Diff': sub})
    return d


def test_probe_diff(d):
    return (len(d['Tags']) + len(d['Attrs']) + len(d['Comps'])) > 0 or d['Items']


# Есть ли в узле хоть что-то из того, что описывает разница (для сброса к умолчанию).
def test_probe_diff_present(target, d):
    for t in d['Tags']:
        if target.find(f"f:{t}", NS) is not None:
            return True
    for a in d['Attrs']:
        if target.get(a) is not None:
            return True
    for cd in d['Comps']:
        tc = target.find(f"f:{cd['Tag']}", NS)
        if tc is not None and test_probe_diff_present(tc, cd['Diff']):
            return True
    return False


def get_probe_diff_label(d):
    parts = list(d['Tags']) + [f"@{a}" for a in d['Attrs']]
    for cd in d['Comps']:
        parts += [f"{cd['Tag']}/{x}" for x in get_probe_diff_label(cd['Diff'])]
    return parts


# Перенести в узел то, что различается: теги пробы заменяют свои (нет в пробе — тег убирается).
def apply_probe_diff(target, probe_el, d, remove_only):
    for t in d['Tags']:
        for x in target.findall(f"f:{t}", NS):
            remove_node_with_ws(x)
        if remove_only:
            continue
        for pn in probe_el.findall(f"f:{t}", NS):
            imp = copy.deepcopy(pn)
            imp.tail = None
            if get_child_rank(local_name(target), t) >= 0:
                insert_child_canonical(target, imp)
                continue
            # Тега нет в корпусном порядке — встаёт перед первым следующим за ним в пробе тегом узла
            ref = None
            sib = pn.getnext()
            while sib is not None and ref is None:
                if _is_el(sib):
                    ref = target.find(f"f:{local_name(sib)}", NS)
                sib = sib.getnext()
            insert_node_at(target, imp, ref, get_child_indent(target))
    for a in d['Attrs']:
        if not remove_only and probe_el.get(a) is not None:
            target.set(a, probe_el.get(a))
        elif a in target.attrib:
            del target.attrib[a]
    for cd in d['Comps']:
        tc = target.find(f"f:{cd['Tag']}", NS)
        pc = probe_el.find(f"f:{cd['Tag']}", NS) if probe_el is not None else None
        if tc is not None:
            apply_probe_diff(tc, pc, cd['Diff'], remove_only)
        elif not remove_only:
            fail(f"у '{target.get('name')}' нет {cd['Tag']} — свойство некуда записать")


def get_probe_owner_tags(key):
    for tag, k, _kind in GENERIC_SCALARS:
        if k.lower() == key.lower():
            return [tag]
    for k, spec in APPEARANCE_SPEC.items():
        if k.lower() == key.lower():
            return [spec[0]]
    return []


# Теги, которые set через эмиттер не трогает: привязка и тип. Теги ручной таблицы (Title, ToolTip…)
# проба переписывает, только если их ключ задан в той же операции, — иначе эмиттер, не зная их
# значения, затёр бы его своим.
PROBE_LOCKED_TAGS = ['DataPath', 'CommandName', 'Type']


def assert_probe_tags(d, k, op, c):
    for t in d['Tags']:
        if t in PROBE_LOCKED_TAGS:
            fail(f"{c}: '{k}' меняет {t} — привязка и тип элемента через set не меняются")
    for t in d['Tags']:
        owners = [sk for sk, spec in SET_PROPS.items() if t in spec['Tags']]
        if owners and not any(o in op for o in owners):
            fail(f"{c}: '{k}' меняет и {t} — укажите в той же операции {' или '.join(owners)}")


def invoke_set_by_emitter(node, props, context, op, c):
    global changed_count
    n = node.get('name')
    nt = local_name(node)
    if nt not in XML_TAG_TO_DSL:
        fail(f"{c}: у {nt} меняются только: {', '.join(get_applicable_set_keys(nt))}")
    st = dict(context)
    for k, v in props.items():
        if v is not None:
            st[k] = v
    full = invoke_set_probe(node, st)
    if local_name(full['El']) != nt:
        tk = [k for k in props if k.lower() in DSL_TAG_MAP_LC]
        fail(f"{c}: '{', '.join(tk)}' — ключ типа элемента; тип через set не меняется")
    removals, applies = [], []
    for k, v in props.items():
        rest = {k2: v2 for k2, v2 in st.items() if k2 != k}
        without = invoke_set_probe(node, rest)
        if v is None:
            # Сброс: убрать то, что ключ пишет при любом значении
            owned = get_probe_owner_tags(k)
            d = {'Tags': owned, 'Attrs': [], 'Comps': [], 'Items': False}
            if not owned:
                alts = ('Low',) if k.lower() == 'displayimportance' else (True, False)
                for alt in alts:
                    wa = dict(rest)
                    wa[k] = alt
                    pa = invoke_set_probe(node, wa)
                    if any("unknown key '" in m for m in pa['Messages']):
                        break
                    da = get_probe_diff(without['El'], pa['El'])
                    if test_probe_diff(da):
                        d = da
                        break
            if not test_probe_diff(d):
                fail(f"{c}: '{k}' сбросить нельзя — неизвестное свойство или у него нет значения по умолчанию; укажите значение")
            assert_probe_tags(d, k, op, c)
            if test_probe_diff_present(node, d):
                removals.append(d)
                op_log.append(f"  * {n}: {k} сброшено")
                changed_count += 1
            else:
                op_log.append(f"  = {n}: {k} — уже по умолчанию")
            continue
        d = get_probe_diff(without['El'], full['El'])
        if test_probe_diff(d):
            if d['Items']:
                fail(f"{c}: '{k}' меняет состав '{n}' — элементы добавляются отдельными операциями")
            assert_probe_tags(d, k, op, c)
            applies.append(d)
            if isinstance(v, bool):
                shown = f"={'true' if v else 'false'}"
            elif isinstance(v, (str, int)):
                shown = f"={v}"
            else:
                shown = ""
            op_log.append(f"  * {n}: {k}{shown} → {', '.join(get_probe_diff_label(d))}")
            changed_count += 1
            continue
        # Разницы нет: ключ неизвестен, значение не распознано или совпадает с умолчанием платформы
        msgs = full['Messages']
        if any(re.search(r"unknown key '" + re.escape(k) + "'", m, re.I) for m in msgs):
            fail(f"{c}: неизвестное свойство '{k}' — ключи те же, что у элемента в form-compile")
        vv = [m2.group(1) for m2 in (re.search(r'Valid values: (.*?)\. Value ignored', m) for m in msgs) if m2]
        if vv:
            fail(f"{c}: {k}='{v}' — значение не распознано; допустимо: {vv[0]}")
        if isinstance(v, bool):
            wa = dict(rest)
            wa[k] = not v
            pa = invoke_set_probe(node, wa)
            da = get_probe_diff(without['El'], pa['El'])
            if test_probe_diff(da):
                assert_probe_tags(da, k, op, c)
                if test_probe_diff_present(node, da):
                    removals.append(da)
                    op_log.append(f"  * {n}: {k}={'true' if v else 'false'} — умолчание платформы, {', '.join(get_probe_diff_label(da))} не пишется")
                    changed_count += 1
                else:
                    op_log.append(f"  = {n}: {k}={'true' if v else 'false'} — уже по умолчанию")
                continue
        fail(f"{c}: '{k}' к {nt} не применимо или значение совпадает с умолчанием (чтобы вернуть умолчание — null)")
    for r in removals:
        apply_probe_diff(node, None, r, True)
    for a in applies:
        apply_probe_diff(node, full['El'], a, False)
    # Значение-умолчание платформа не пишет — перенесённый тег с ним убирается
    for c in list(node):
        if not _is_el(c) or any(_is_el(x) for x in c):
            continue
        if enum_default_values.get(f"{local_name(node)}.{local_name(c)}") == (c.text or ''):
            remove_node_with_ws(c)


# --- Удаление ---

DCSSET_NS = "http://v8.1c.ru/8.1/data-composition-system/settings"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
NS["dcsset"] = DCSSET_NS
remove_log = []
removed_count = 0
left_handlers = []
change_log = []
section_changed = 0
warn_log = []
module_outline = None
_module_scan = None


# Сканер BSL: строковые литералы (с "" и многострочными продолжениями «|») и комментарии // отделяются
# от кода, номера строк сохраняются. Lines — строки текста; Code — они же без комментариев, литерал
# заменён на ""; Literals — {Line, Text, Prefix — код этой строки слева от литерала}.
def get_bsl_scan(text):
    lines = text.replace("\r", "").split("\n")
    code = []
    mask = []
    lits = []
    in_str = False
    cur = None
    cur_line = 0
    cur_prefix = ""
    cur_col = -1
    for i, line in enumerate(lines):
        # строка без кавычек вне литерала — только отрезать комментарий
        if not in_str and '"' not in line:
            k = line.find('//')
            code.append(line[:k] if k >= 0 else line)
            mask.append(line[:k] + ' ' * (len(line) - k) if k >= 0 else line)
            continue
        sb = []
        mk = list(line)
        j = 0
        if in_str:
            # продолжение многострочного литерала: пробелы, затем «|»
            while j < len(line) and line[j] in (' ', '\t'):
                j += 1
            # строка «//…» между строками литерала — комментарий, литерал продолжается на следующей
            if line.startswith('//', j):
                code.append("")
                mask.append(' ' * len(line))
                continue
            if j < len(line) and line[j] == '|':
                mk[j] = ' '
                j += 1
            cur += "\n"
            cur_col = -1
        while j < len(line):
            c = line[j]
            if in_str:
                if c == '"':
                    if j + 1 < len(line) and line[j + 1] == '"':
                        cur += '"'
                        mk[j] = ' '
                        mk[j + 1] = ' '
                        j += 2
                        continue
                    in_str = False
                    lits.append({"Line": cur_line, "Text": cur, "Prefix": cur_prefix, "Col": cur_col})
                    sb.append('""')
                    j += 1
                    continue
                cur += c
                mk[j] = ' '
                j += 1
                continue
            if c == '/' and j + 1 < len(line) and line[j + 1] == '/':
                for q in range(j, len(mk)):
                    mk[q] = ' '
                break
            if c == '"':
                in_str = True
                cur = ""
                cur_line = i + 1
                cur_prefix = "".join(sb)
                cur_col = j + 1
                j += 1
                continue
            sb.append(c)
            j += 1
        code.append("".join(sb))
        mask.append("".join(mk))
    return {"Lines": lines, "Code": code, "Mask": mask, "Literals": lits}


# Модуль формы — рядом с Form.xml: <...>/Ext/Form/Module.bsl.
def get_module_scan():
    global _module_scan
    if _module_scan is not None:
        return _module_scan
    scan = {"Exists": False, "Raw": "", "RawLines": [], "Lines": [], "Code": [], "Mask": [], "Literals": []}
    path = os.path.join(os.path.dirname(resolved_form_path), "Form", "Module.bsl")
    if os.path.exists(path):
        scan["Exists"] = True
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as fh:  # как ReadAllText в PS-порту
            scan["Raw"] = fh.read()
        scan["RawLines"] = scan["Raw"].split("\n")
        bsl = get_bsl_scan(scan["Raw"])
        scan["Lines"] = bsl["Lines"]
        scan["Code"] = bsl["Code"]
        scan["Mask"] = bsl["Mask"]
        scan["Literals"] = bsl["Literals"]
    _module_scan = scan
    return scan


# Где имя элемента/команды передают строкой: Найти("X"), ПолеКомпоновкиДанных("X"), ПутьКДанным = "X",
# УстановитьСвойствоЭлементаФормы(Элементы, "X", …); реквизита — ещё РеквизитФормыВЗначение("X") и
# ЗначениеВРеквизитФормы(…, "X").
ITEM_LITERAL_CONTEXT = r'((?<!\w)(Найти|Find|ПолеКомпоновкиДанных|DataCompositionField)\s*\(\s*|(?<!\w)(ПутьКДанным|DataPath)\s*=\s*|(?<!\w)(Элементы|Items)\s*,\s*)$'
ATTR_LITERAL_CONTEXT = r'((?<!\w)(ПолеКомпоновкиДанных|DataCompositionField|РеквизитФормыВЗначение|FormAttributeToValue)\s*\(\s*|(?<!\w)(ЗначениеВРеквизитФормы|ValueToFormAttribute)\s*\(.*,\s*|(?<!\w)(ПутьКДанным|DataPath)\s*=\s*)$'


# Номера строк модуля, где есть ссылка на имя. kind: element | command | attribute.
def find_module_refs(name, kind):
    scan = get_module_scan()
    hits = set()
    if not scan["Exists"]:
        return []
    n = re.escape(name)
    if kind == 'attribute':
        mm = get_module_methods()
        local_names = find_module_decl(name)['Locals']
    for i, code in enumerate(scan["Code"]):
        if kind == 'element':
            if re.search(rf"(?<!\w)(Элементы|Items|ПодчиненныеЭлементы|ChildItems)\s*\.\s*{n}(?!\w)", code, re.I):
                hits.add(i + 1)
        elif kind == 'command':
            if re.search(rf"(?<!\w)(Команды|Commands)\s*\.\s*{n}(?!\w)", code, re.I):
                hits.add(i + 1)
        elif kind == 'parameter':
            if re.search(rf"(?<!\w)(Параметры|Parameters)\s*\.\s*{n}(?!\w)", code, re.I):
                hits.add(i + 1)
        else:
            # Реквизит формы: имя целым словом не после точки; после точки — только ЭтаФорма./ЭтотОбъект.
            # В методе без контекста реквизитов формы нет; где имя объявлено локально, голое имя — локальное
            if name.lower() not in code.lower():
                continue
            meth = get_method_at(mm, i + 1)
            if meth is not None and meth['noCtx']:
                continue
            is_local = meth is not None and meth['name'] in local_names
            for m in re.finditer(rf"(?<!\w){n}(?!\w)", code, re.I):
                before = code[:m.start()]
                if re.search(r'\.\s*$', before):
                    if re.search(r'(?<![\w.])(ЭтаФорма|ЭтотОбъект|ThisForm|ThisObject)\s*\.\s*$', before, re.I):
                        hits.add(i + 1)
                elif not is_local:
                    hits.add(i + 1)
    # Строкой имя передают только в узком наборе вызовов (по корпусу) — остальные литералы
    # (параметры запроса, ключи структур) с именем совпадают случайно и ссылкой не считаются.
    ctx_pat = ATTR_LITERAL_CONTEXT if kind == 'attribute' else ITEM_LITERAL_CONTEXT
    for lit in scan["Literals"]:
        t = lit["Text"]
        match = t.lower() == name.lower() or (kind == 'attribute' and t.lower().startswith(name.lower() + "."))
        if match and re.search(ctx_pat, lit["Prefix"], re.I):
            hits.add(lit["Line"])
    return sorted(hits)


def format_module_refs(lines):
    scan = get_module_scan()
    out = []
    for l in lines[:5]:
        out.append(f"  Module.bsl:{l}: {scan['Lines'][l - 1].strip()}")
    if len(lines) > 5:
        out.append(f"  … и ещё {len(lines) - 5}")
    return "\n".join(out)


# Обработчики удаляемого, которые есть процедурами в модуле, — в отчёт: мёртвый код, решает автор.
def add_left_handlers(handlers):
    scan = get_module_scan()
    if not scan["Exists"]:
        return
    for h in handlers:
        if not h or h.lower() in [x.lower() for x in left_handlers]:
            continue
        pat = rf"^\s*((Асинх|Async)\s+)?(Процедура|Функция|Procedure|Function)\s+{re.escape(h)}\s*\("
        if re.search(pat, scan["Raw"], re.I | re.M):
            left_handlers.append(h)


def test_borrowed(name, kind):
    if not is_extension:
        return False
    bf = root.find("f:BaseForm", NS)
    target = name.lower()
    if kind == 'element':
        cands = [n for n in bf.iterdescendants() if _is_el(n) and n.get("name") is not None]
    elif kind == 'command':
        cands = bf.findall("f:Commands/f:Command", NS)
    elif kind == 'parameter':
        cands = bf.findall("f:Parameters/f:Parameter", NS)
    else:
        cands = bf.findall("f:Attributes/f:Attribute", NS)
    for n in cands:
        if etree.QName(n.tag).namespace == FORM_NS and (n.get("name") or "").lower() == target:
            if kind != 'element' or local_name(n.getparent()) == 'ChildItems':
                return True
    return False


# Ближайший именованный элемент формы, которому принадлежит узел.
def get_owner_element(node):
    cur = node
    while cur is not None:
        if _is_el(cur) and etree.QName(cur.tag).namespace == FORM_NS and cur.get("name") is not None and \
                (cur.getparent() is not None and local_name(cur.getparent()) == 'ChildItems' or local_name(cur) in COMPANION_TAGS):
            return cur
        cur = cur.getparent()
    return None


def get_element_scopes():
    scopes = []
    if root_ci is not None:
        scopes.append(root_ci)
    acb_node = root.find("f:AutoCommandBar", NS)
    if acb_node is not None:
        scopes.append(acb_node)
    return scopes


def get_named_in_subtree(node):
    names = [node.get("name")]
    for d in node.iterdescendants():
        if _is_el(d) and d.get("name") is not None and etree.QName(d.tag).namespace == FORM_NS and \
                (local_name(d.getparent()) == 'ChildItems' or local_name(d) in COMPANION_TAGS):
            names.append(d.get("name"))
    return names


def _text(t):
    return "".join(t.itertext()).strip()


def _uniq(seq):
    out = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


def _form_ca():
    return root.find("f:Attributes/f:ConditionalAppearance", NS)


# Общий удалитель элементов: каскад зависимых кнопок и дополнений поиска, отказ при ссылках из
# модуля и из привязанных полей, чистка условного оформления.
def remove_form_elements(roots, ctx, reason):
    global removed_count
    # Вложенные в другие удаляемые — поглощаются
    items = []
    for r in roots:
        if not any(o is not r and is_inside(r, o) for o in roots):
            items.append({"Node": r, "Reason": reason})
    for it in list(items):
        for nm in get_named_in_subtree(it["Node"]):
            if test_borrowed(nm, 'element'):
                fail(f"{ctx}: '{nm}' — заимствованный элемент, платформа не даёт удалять его в расширении; чтобы скрыть — {{\"set\": \"{nm}\", \"visible\": false}}")

    # Каскад: кнопки, дополнения поиска; отказ: прочие привязки Items.X…
    changed = True
    blockers = []
    while changed:
        changed = False
        removed_names = {}
        for it in items:
            for nm in get_named_in_subtree(it["Node"]):
                removed_names[nm.lower()] = nm
        blockers = []
        for s in get_element_scopes():
            for t in s.iterdescendants():
                if not _is_el(t):
                    continue
                ln = local_name(t)
                if not (ln == 'CommandName' or ln == 'CommandSource' or ln.endswith('DataPath') or (ln == 'Item' and local_name(t.getparent()) == 'AdditionSource')):
                    continue
                txt = _text(t)
                target = None
                m = re.match(r'^Form\.Item\.([^.]+)\.', txt, re.I)
                if m:
                    target = m.group(1)
                elif ln == 'CommandSource' and re.match(r'^Item\.([^.]+)$', txt, re.I):
                    target = re.match(r'^Item\.([^.]+)$', txt, re.I).group(1)
                elif re.match(r'^Items\.([^.]+)\.', txt, re.I):
                    target = re.match(r'^Items\.([^.]+)\.', txt, re.I).group(1)
                elif ln == 'Item':
                    target = txt
                if not target or target.lower() not in removed_names:
                    continue
                owner = get_owner_element(t)
                if owner is None:
                    continue
                if any(is_inside(owner, it["Node"]) for it in items):
                    continue
                ol = local_name(owner)
                if ol in ('Button', 'ButtonGroup', 'Popup', 'CommandBar', 'SearchStringAddition', 'ViewStatusAddition', 'SearchControlAddition'):
                    items.append({"Node": owner, "Reason": f"зависел от удалённого {removed_names[target.lower()]}"})
                    changed = True
                    break
                blockers.append(f"{owner.get('name')} ({ol}, {ln} = {txt})")
            if changed:
                break
    if blockers:
        fail(f"{ctx}: на удаляемое ссылаются элементы, которые остаются: {'; '.join(_uniq(blockers))} — удали их в том же remove или перепривяжи")

    # Заимствованное и ссылки из модуля — по всем удаляемым именам
    all_names = []
    for it in items:
        all_names += get_named_in_subtree(it["Node"])
    all_names = _uniq(all_names)
    for nm in all_names:
        if test_borrowed(nm, 'element'):
            fail(f"{ctx}: '{nm}' — заимствованный элемент, платформа не даёт удалять его в расширении; чтобы скрыть — {{\"set\": \"{nm}\", \"visible\": false}}")
    for nm in all_names:
        refs = find_module_refs(nm, 'element')
        if refs:
            fail(f"{ctx}: на элемент '{nm}' ссылается модуль формы — сначала убери обращения из кода:\n{format_module_refs(refs)}")

    # Командный интерфейс формы: пункт с параметром из текущей строки удаляемого — каскадом
    cif = root.find("f:CommandInterface", NS)
    if cif is not None:
        lower_names = {nm.lower() for nm in all_names}
        for a in list(cif.findall(".//f:Item/f:Attribute", NS)):
            m = re.match(r'^~?Items\.([^.]+)(\.|$)', _text(a), re.I)
            if m and m.group(1).lower() in lower_names:
                item = a.getparent()
                parent = item.getparent()
                remove_node_with_ws(item)
                while parent is not root and get_first_element_child(parent) is None:
                    up = parent.getparent()
                    remove_node_with_ws(parent)
                    parent = up
                remove_log.append(f"  - командный интерфейс: пункт с параметром {_text(a)}")

    # Обработчики событий удаляемого
    handlers = []
    for it in items:
        for ev in it["Node"].iter(f"{{{FORM_NS}}}Event"):
            handlers.append(_text(ev))
    add_left_handlers(handlers)

    # Условное оформление: поле удаляемого элемента — из списка оформляемых; пустой список
    # означал бы «вся форма», поэтому такое правило уходит целиком.
    ca = _form_ca()
    if ca is not None:
        lower = {nm.lower() for nm in all_names}
        for rule in list(ca.findall("dcsset:item", NS)):
            sel = rule.find("dcsset:selection", NS)
            if sel is None:
                continue
            hit = False
            for si in list(sel.findall("dcsset:item", NS)):
                f = si.find("dcsset:field", NS)
                if f is not None and _text(f).lower() in lower:
                    remove_log.append(f"  - условное оформление: поле {_text(f)} убрано из правила")
                    remove_node_with_ws(si)
                    hit = True
            if hit and get_first_element_child(sel) is None:
                remove_node_with_ws(rule)
                remove_log.append("  - условное оформление: правило без оформляемых полей удалено")
        if get_first_element_child(ca) is None:
            remove_node_with_ws(ca)

    for it in items:
        node = it["Node"]
        name = node.get("name")
        # вложенные элементы для отчёта — без служебных узлов
        shown = [d.get("name") for d in node.iterdescendants()
                 if _is_el(d) and d.get("name") is not None and etree.QName(d.tag).namespace == FORM_NS and local_name(d.getparent()) == 'ChildItems']
        tail = ""
        if shown:
            lst = ", ".join(shown[:10])
            if len(shown) > 10:
                lst += f", … и ещё {len(shown) - 10}"
            tail = f" (+ {lst})"
        why = f" — {it['Reason']}" if it["Reason"] else ""
        ci = node.getparent()
        holder = ci.getparent()
        remove_node_with_ws(node)
        remove_if_empty_child_items(ci)
        # Опустевшая командная панель или меню — пустым тегом, как пишет платформа
        if holder is not None and local_name(holder) in COMPANION_TAGS and get_first_element_child(holder) is None:
            for c in list(holder):
                holder.remove(c)
            holder.text = None
        remove_log.append(f"  - {name} [{local_name(node)}]{tail}{why}")
        removed_count += 1


def invoke_remove(op, idx):
    ctx = f"elements[{idx}] remove"
    assert_op_keys(op, ['remove'], ctx)
    names = _names_of(op.get("remove"))
    if not names:
        fail(f"{ctx}: укажи имя элемента или список имён")
    nodes = []
    seen = set()
    for n in names:
        if n.lower() in seen:
            fail(f"{ctx}: '{n}' указан дважды")
        seen.add(n.lower())
        node = find_form_element(n)
        if node is None:
            fail(f"{ctx}: элемент '{n}' не найден в форме")
        if local_name(node.getparent()) != 'ChildItems' or local_name(node) in COMPANION_TAGS:
            fail(f"{ctx}: '{n}' — служебный узел ({local_name(node)}) своего элемента, удаляется только вместе с ним")
        nodes.append(node)
    remove_form_elements(nodes, ctx, "")


def remove_form_command(op, idx):
    global removed_count
    ctx = f"commands[{idx}] remove"
    assert_op_keys(op, ['remove'], ctx)
    name = str(op.get("remove"))
    sec = root.find("f:Commands", NS)
    cmd = None
    if sec is not None:
        for c in sec.findall("f:Command", NS):
            if (c.get("name") or "").lower() == name.lower():
                cmd = c
                break
    if cmd is None:
        fail(f"{ctx}: команда '{name}' не найдена в форме")
    name = cmd.get("name")
    if test_borrowed(name, 'command'):
        fail(f"{ctx}: '{name}' — заимствованная команда, платформа не даёт удалять её в расширении")
    refs = find_module_refs(name, 'command')
    if refs:
        fail(f"{ctx}: на команду '{name}' ссылается модуль формы — сначала убери обращения из кода:\n{format_module_refs(refs)}")

    # Кнопки команды — через общий удалитель (их имена тоже проверяются по модулю)
    buttons = []
    for s in get_element_scopes():
        for cn in s.iter(f"{{{FORM_NS}}}CommandName"):
            if _text(cn).lower() == f"form.command.{name}".lower():
                b = get_owner_element(cn)
                if b is not None:
                    buttons.append(b)
    if buttons:
        remove_form_elements(buttons, ctx, f"кнопка удалённой команды {name}")

    # Пункты командного интерфейса формы
    ci = root.find("f:CommandInterface", NS)
    if ci is not None:
        for c in list(ci.findall(".//f:Item/f:Command", NS)):
            if _text(c).lower() != f"form.command.{name}".lower():
                continue
            item = c.getparent()
            parent = item.getparent()
            remove_node_with_ws(item)
            while parent is not root and get_first_element_child(parent) is None:
                up = parent.getparent()
                remove_node_with_ws(parent)
                parent = up
            remove_log.append(f"  - командный интерфейс: пункт команды {name}")

    add_left_handlers([_text(a) for a in cmd.findall("f:Action", NS)])
    remove_node_with_ws(cmd)
    if get_first_element_child(sec) is None:
        remove_node_with_ws(sec)
    remove_log.append(f"  - команда {name}")
    removed_count += 1


def remove_form_attribute(op, idx):
    global removed_count
    ctx = f"attributes[{idx}] remove"
    assert_op_keys(op, ['remove'], ctx)
    name = str(op.get("remove"))
    sec = root.find("f:Attributes", NS)
    attr = None
    if sec is not None:
        for a in sec.findall("f:Attribute", NS):
            if (a.get("name") or "").lower() == name.lower():
                attr = a
                break
    if attr is None:
        fail(f"{ctx}: реквизит '{name}' не найден в форме")
    name = attr.get("name")
    main = attr.find("f:MainAttribute", NS)
    if main is not None and _text(main) == 'true':
        fail(f"{ctx}: '{name}' — основной реквизит формы, он не удаляется")
    if test_borrowed(name, 'attribute'):
        fail(f"{ctx}: '{name}' — заимствованный реквизит, платформа не даёт удалять его в расширении")
    refs = find_module_refs(name, 'attribute')
    if refs:
        fail(f"{ctx}: к реквизиту '{name}' обращается модуль формы — сначала убери обращения из кода:\n{format_module_refs(refs)}")

    # Привязки в форме: пути данных элементов и поля условного оформления
    def is_path(t):
        return t.lower() == name.lower() or t.lower().startswith(name.lower() + ".")

    users = []
    for s in get_element_scopes():
        for t in s.iterdescendants():
            if not _is_el(t) or not local_name(t).endswith('DataPath'):
                continue
            if is_path(_text(t)):
                o = get_owner_element(t)
                if o is not None:
                    users.append(f"{o.get('name')} ({local_name(t)})")
    ca = _form_ca()
    if ca is not None:
        for t in ca.iterdescendants():
            if not _is_el(t) or etree.QName(t.tag).namespace != DCSSET_NS or local_name(t) not in ('left', 'right'):
                continue
            xt = t.get(f"{{{XSI_NS}}}type") or ""
            if xt.endswith(':Field') and is_path(_text(t)):
                users.append(f"условное оформление (отбор по {_text(t)})")
    cif = root.find("f:CommandInterface", NS)
    if cif is not None:
        for a in cif.findall(".//f:Item/f:Attribute", NS):
            at = _text(a).lstrip('~')
            if is_path(at):
                users.append(f"командный интерфейс (параметр {_text(a)})")
    if users:
        fail(f"{ctx}: к реквизиту '{name}' привязаны: {'; '.join(_uniq(users))} — удали или перепривяжи их раньше (elements выполняются до attributes)")
    remove_node_with_ws(attr)
    if get_first_element_child(sec) is None:
        for c in list(sec):
            sec.remove(c)
        sec.text = None
    remove_log.append(f"  - реквизит {name}")
    removed_count += 1


# ── 9e. Секции формы ──

# Узел-секция корня формы; нет — создаётся на своём месте (порядок корня — по корпусу).
def get_or_create_root_section(tag):
    sec = root.find(f"f:{tag}", NS)
    if sec is not None:
        return sec
    sec = etree.Element(f"{{{FORM_NS}}}{tag}")
    insert_root_child(sec)
    return sec


def insert_root_child(node):
    rank = get_form_root_rank(local_name(node))
    ref = None
    for c in root:
        if not _is_el(c):
            continue
        if get_form_root_rank(local_name(c)) > rank:
            ref = c
            break
    insert_node_at(root, node, ref, get_child_indent(root))


# Вывод эмиттера form-compile во фрагмент: функция пишет в lines; результат — узлы верхнего уровня.
def invoke_section_emit(emit, root_type='', normalize=False):
    global next_elem_id
    save_id = next_elem_id
    xml_lines.clear()
    X(f"<_F {ALL_NS_DECL}>")
    emit(xml_lines)
    X("</_F>")
    next_elem_id = save_id
    # Перечисления — к виду платформы, как в form-compile: у тегов прямо под корнем фрагмента — по root_type
    # (свойства формы); normalize — у вложенных узлов по их типу (добавляемые реквизиты и команды)
    text = "\n".join(xml_lines)
    if root_type or normalize:
        text = normalize_enum_tags(text, root_type)
    return import_element_nodes(parse_fragment(text))


# Свойство формы: значение — как в form-compile; null — убрать.
def set_form_property(key, value):
    global form_changed
    if value is not None and not isinstance(value, (str, bool, int, float)):
        fail(f"properties.{key}: значение — строка, число или true/false")
    empty = value is None or (isinstance(value, str) and value == '')
    node = invoke_section_emit(lambda lines: emit_properties(lines, {key: 'x' if empty else value}, '\t'), '' if empty else 'Form')[0]
    tag = local_name(node)
    existing = root.find(f"f:{tag}", NS)
    if empty:
        if existing is not None:
            remove_node_with_ws(existing)
            form_log.append(f"  * {tag} убрано")
            form_changed += 1
        return
    node.tail = None
    if existing is not None:
        node.tail = existing.tail
        root.replace(existing, node)
    else:
        insert_root_child(node)
    form_log.append(f"  * {tag}={node.text or ''}")
    form_changed += 1


# Снять привязки события у формы или элемента: callType пуст — все (в расширении у события их бывает
# несколько), иначе — только эту. Пустой <Events> убирается. Возвращает снятые узлы.
def remove_event_bindings(owner, ev_name, call_type):
    sec = owner.find("f:Events", NS)
    hits = []
    if sec is not None:
        for e in sec.findall("f:Event", NS):
            if (e.get('name') or '').lower() == ev_name.lower() and (not call_type or (e.get('callType') or '').lower() == call_type.lower()):
                hits.append(e)
    for e in hits:
        remove_node_with_ws(e)
    if hits and get_first_element_child(sec) is None:
        remove_node_with_ws(sec)
    return hits


# Обработчики, отвязанные снятием или заменой. Проверяются в конце запуска (resolve_unbound_handlers):
# правка могла привязать то же имя к другому событию.
unbound_handlers = []


def add_unbound_handlers(handlers):
    unbound_handlers.extend(h for h in handlers if h)


# Отвязанные, которые форма больше не вызывает, — в «Handlers left in module». Копия исходной формы
# в <BaseForm> расширения не в счёт: её привязки — не привязки расширения.
def resolve_unbound_handlers():
    if not unbound_handlers:
        return
    base = root.find("f:BaseForm", NS)
    in_base = set(base.iter()) if base is not None else set()
    bound = {(e.text or '').strip().lower() for e in root.iter(f"{{{FORM_NS}}}Event", f"{{{FORM_NS}}}Action") if e not in in_base}
    left = [h for h in unbound_handlers if h.lower() not in bound]
    if left:
        add_left_handlers(left)


# События формы — как events элемента: объект { Событие: обработчик | { handler, callType } | [ … ] } вешает
# или заменяет, null — снимает; список [ Событие | { event, callType } ] — имена по конвенции.
def add_form_events_dsl(events):
    global form_changed
    update_form_owner()
    adds = []
    if isinstance(events, list):
        for v in events:
            is_obj = isinstance(v, dict)
            n = resolve_event_name('Form', v.get('event') if is_obj else v, 'Form events')
            h = ('' if v.get('handler') is None else str(v.get('handler'))) if is_obj else ''
            ct = normalize_call_type(v.get('callType'), 'Form', n) if is_obj else ''
            if not ct and is_extension:
                ct = 'Before'
            if not h:
                # Имя по конвенции типовых (ПриСозданииНаСервере); у события вне каталога его нет
                if not get_event_entry('Form', n):
                    fail(f"events: у события формы {n} укажите имя обработчика — имени по конвенции для него нет")
                h = get_handler_name('', n, 'Form', ct)
            adds.append((n, h, ct))
    elif isinstance(events, dict):
        for e_key, val in events.items():
            n = resolve_event_name('Form', e_key, 'Form events')
            if val == []:
                fail(f"events: событие формы {n} — пустой список; чтобы снять обработчик, укажите null")
            for v in (val if isinstance(val, list) else [val]):
                is_obj = isinstance(v, dict)
                h = ('' if v.get('handler') is None else str(v.get('handler'))) if is_obj else ('' if v is None else str(v))
                ct = normalize_call_type(v.get('callType'), 'Form', n) if is_obj else ''
                if not h:
                    # null — снять: без callType — все привязки события, с callType — только эту
                    ct_str = f"[{ct}]" if ct else ""
                    hits = remove_event_bindings(root, n, ct)
                    if not hits:
                        fail(f"events: событие формы {n}{ct_str} не обрабатывается — снимать нечего")
                    for hit in hits:
                        hc = hit.get('callType') or ''
                        hc_str = f"[{hc}]" if hc else ""
                        form_log.append(f"  - event {n}{hc_str} -> {hit.text or ''}")
                        form_changed += 1
                    add_unbound_handlers([hit.text or '' for hit in hits])
                    continue
                if not ct and is_extension:
                    ct = 'Before'
                adds.append((n, h, ct))
    else:
        fail("events — объект { Событие: обработчик } или список событий")

    sec = None
    for n, h, ct in adds:
        test_event_pairs([(n, '', '')], 'Form', '')
        ct_str = f"[{ct}]" if ct else ""
        register_handler(h, 'form', 'Form', n)
        if sec is None:
            sec = root.find("f:Events", NS)
        if sec is not None:
            dup = None
            for e in sec.findall("f:Event", NS):
                if (e.get('name') or '').lower() == n.lower() and (e.get('callType') or '').lower() == ct.lower():
                    dup = e
                    break
            if dup is not None:
                old = dup.text or ''
                if old.lower() == h.lower():
                    form_log.append(f"  = event {n}{ct_str} -> {h} already bound")
                    continue
                # Другое имя — замена: у события один обработчик (на вид вызова)
                dup.text = h
                add_unbound_handlers([old])
                form_log.append(f"  ~ event {n}{ct_str}: {old} -> {h}")
                form_changed += 1
                continue
        if sec is None:
            sec = get_or_create_root_section('Events')
        ev = etree.Element(f"{{{FORM_NS}}}Event")
        ev.set('name', n)
        if ct:
            ev.set('callType', ct)
        ev.text = h
        insert_node_at(sec, ev, get_event_insert_ref(sec, 'Form', n, ct), get_child_indent(sec))
        form_log.append(f"  + event {n}{ct_str} -> {h}")
        form_changed += 1


# Исключённые команды: список имён — исключить; { remove: [...] } — вернуть.
def update_excluded_commands(spec):
    global form_changed
    if isinstance(spec, dict):
        assert_op_keys(spec, ['remove'], "excludedCommands")
        sec = root.find("f:CommandSet", NS)
        for n in _names_of(spec.get('remove')):
            hit = None
            if sec is not None:
                for e in sec.findall("f:ExcludedCommand", NS):
                    if (e.text or '').strip().lower() == n.lower():
                        hit = e
                        break
            if hit is None:
                fail(f"excludedCommands: команда '{n}' не исключена в форме")
            remove_node_with_ws(hit)
            form_log.append(f"  - исключение команды {n}")
            form_changed += 1
        if sec is not None and get_first_element_child(sec) is None:
            remove_node_with_ws(sec)
        return
    sec = None
    for n in _names_of(spec):
        if sec is None:
            sec = get_or_create_root_section('CommandSet')
        if any((e.text or '').strip().lower() == n.lower() for e in sec.findall("f:ExcludedCommand", NS)):
            form_log.append(f"  = команда {n} уже исключена")
            continue
        e = etree.Element(f"{{{FORM_NS}}}ExcludedCommand")
        e.text = n
        insert_node_at(sec, e, None, get_child_indent(sec))
        form_log.append(f"  + исключена команда {n}")
        form_changed += 1


# Параметры формы — по порядку: определения — как в form-compile; { remove: имя | [...] } — удалить;
# { set: имя, … } — изменить.
def update_form_parameters(lst):
    global form_changed
    for i, p in enumerate(lst if isinstance(lst, list) else [lst]):
        if isinstance(p, dict) and 'remove' in p:
            assert_op_keys(p, ['remove'], f"parameters[{i}] remove")
            for n in _names_of(p.get('remove')):
                sec = root.find("f:Parameters", NS)
                hit = None
                if sec is not None:
                    for e in sec.findall("f:Parameter", NS):
                        if (e.get('name') or '').lower() == n.lower():
                            hit = e
                            break
                if hit is None:
                    fail(f"parameters[{i}] remove: параметр '{n}' не найден в форме")
                refs = find_module_refs(n, 'parameter')
                if refs:
                    fail(f"parameters[{i}] remove: к параметру '{n}' обращается модуль формы — сначала убери обращения из кода:\n{format_module_refs(refs)}")
                remove_node_with_ws(hit)
                if get_first_element_child(sec) is None:
                    remove_node_with_ws(sec)
                form_log.append(f"  - параметр {n}")
                form_changed += 1
        elif isinstance(p, dict) and 'set' in p:
            invoke_param_set(p, i)
        elif isinstance(p, dict) and 'rename' in p:
            invoke_param_rename(p, i)
        else:
            assert_op_keys(p, PARAM_KEYS, f"parameters[{i}] '{p.get('name')}'")
            sec = get_or_create_root_section('Parameters')
            for e in sec.findall("f:Parameter", NS):
                if (e.get('name') or '').lower() == str(p.get('name')).lower():
                    fail(f"parameters: параметр '{p.get('name')}' уже есть в форме; изменить: {{ \"set\": \"{p.get('name')}\", … }}")
            wrap = invoke_section_emit(lambda lines: emit_parameters(lines, [p], '\t'))[0]
            for node in list(wrap.findall("f:Parameter", NS)):
                wrap.remove(node)
                node.tail = None
                insert_node_at(sec, node, None, get_child_indent(sec))
                form_log.append(f"  + параметр {node.get('name')}")
                form_changed += 1


# Условное оформление: правила — как в form-compile; добавляются в конец оформления формы.
def add_form_conditional_appearance(items):
    global form_changed
    items = items if isinstance(items, list) else [items]
    if not items:
        return
    attrs = get_or_create_root_section('Attributes')
    ca = attrs.find("f:ConditionalAppearance", NS)
    wrap = invoke_section_emit(lambda lines: emit_conditional_appearance(lines, items, '\t\t', wrap_tag='ConditionalAppearance'))[0]
    if ca is None:
        wrap.tail = None
        insert_node_at(attrs, wrap, None, get_child_indent(attrs))
        n = len([c for c in wrap if _is_el(c)])
    else:
        n = 0
        for r in [c for c in wrap if _is_el(c)]:
            wrap.remove(r)
            r.tail = None
            insert_node_at(ca, r, None, get_child_indent(ca))
            n += 1
    form_log.append(f"  + условное оформление: правил {n}")
    form_changed += n


# Командный интерфейс: пункты панелей — как в form-compile; добавляются в конец своей панели.
def add_form_command_interface(ci):
    global form_changed
    nodes = invoke_section_emit(lambda lines: emit_command_interface(lines, ci, '\t'))
    if not nodes:
        return
    wrap = nodes[0]
    sec = root.find("f:CommandInterface", NS)
    if sec is None:
        wrap.tail = None
        insert_root_child(wrap)
        for pn in [c for c in wrap if _is_el(c)]:
            form_log.append(f"  + командный интерфейс, {local_name(pn)}: пунктов {len(pn.findall('f:Item', NS))}")
            form_changed += 1
        return
    for pn in [c for c in wrap if _is_el(c)]:
        target = sec.find(f"f:{local_name(pn)}", NS)
        if target is None:
            wrap.remove(pn)
            pn.tail = None
            # Как в выгрузке: панель навигации раньше командной панели
            ref = sec.find("f:CommandBar", NS) if local_name(pn) == 'NavigationPanel' else None
            insert_node_at(sec, pn, ref, get_child_indent(sec))
            cnt = len(pn.findall('f:Item', NS))
        else:
            cnt = 0
            for it in list(pn.findall("f:Item", NS)):
                pn.remove(it)
                it.tail = None
                insert_node_at(target, it, None, get_child_indent(target))
                cnt += 1
        form_log.append(f"  + командный интерфейс, {local_name(pn)}: пунктов {cnt}")
        form_changed += 1


# Обработчики, которые были в форме до правки: callType по умолчанию ставится только новым
_preexisting_handlers = set(n for n in root.iter(f"{{{FORM_NS}}}Event", f"{{{FORM_NS}}}Action"))

# ── 9f. Реквизиты, команды, параметры: изменение (set), колонки по пути ──

# Ключи записей — те, что читают эмиттеры form-compile, с их синонимами. Эмиттер незнакомый ключ
# молча пропустил бы — поэтому он ошибка.
ATTR_KEYS = ['name', 'title', 'type', 'valueType', 'typeDescription', 'описаниеТипов', 'типЗначений', 'planner', 'chart', 'main', 'view', 'edit', 'savedData', 'save', 'fillCheck', 'fillChecking', 'useAlways', 'functionalOptions', 'columns', 'additionalColumns', 'settings']
COL_KEYS = ['name', 'title', 'type', 'fillCheck', 'fillChecking', 'functionalOptions', 'view', 'edit', 'useAlways']
CMD_KEYS = ['name', 'title', 'tooltip', 'use', 'shortcut', 'picture', 'loadTransparent', 'action', 'actions', 'callType', 'functionalOptions', 'representation', 'modifiesSavedData', 'currentRowUse', 'table', 'associatedTableElementId', 'используемаяТаблица']
PARAM_KEYS = ['name', 'type', 'key']

# Тег, который пишет ключ. Ключи одного тега меняются одной пробой (action + callType, picture + loadTransparent).
ATTR_KEY_TAGS = CIDict({'title': 'Title', 'type': 'Type', 'valueType': 'Settings', 'typeDescription': 'Settings', 'описаниеТипов': 'Settings', 'типЗначений': 'Settings', 'planner': 'Settings', 'chart': 'Settings', 'view': 'View', 'edit': 'Edit', 'savedData': 'SavedData', 'save': 'Save', 'fillCheck': 'FillCheck', 'fillChecking': 'FillCheck', 'useAlways': 'UseAlways', 'functionalOptions': 'FunctionalOptions', 'settings': 'Settings'})
COL_KEY_TAGS = CIDict({'title': 'Title', 'type': 'Type', 'fillCheck': 'FillCheck', 'fillChecking': 'FillCheck', 'functionalOptions': 'FunctionalOptions', 'view': 'View', 'edit': 'Edit'})
CMD_KEY_TAGS = CIDict({'title': 'Title', 'tooltip': 'ToolTip', 'use': 'Use', 'shortcut': 'Shortcut', 'picture': 'Picture', 'loadTransparent': 'Picture', 'action': 'Action', 'actions': 'Action', 'callType': 'Action', 'functionalOptions': 'FunctionalOptions', 'representation': 'Representation', 'modifiesSavedData': 'ModifiesSavedData', 'currentRowUse': 'CurrentRowUse', 'table': 'AssociatedTableElementId', 'associatedTableElementId': 'AssociatedTableElementId', 'используемаяТаблица': 'AssociatedTableElementId'})
PARAM_KEY_TAGS = CIDict({'type': 'Type', 'key': 'KeyParameter'})

# Ключи настроек динамического списка — теги, которые они пишут; отбор, параметры данных, сортировка и
# оформление — части пользовательских настроек (ListSettings), меняются по отдельности
DL_KEY_TAGS = CIDict({'query': ['ManualQuery', 'QueryText'], 'manualQuery': ['ManualQuery'], 'dynamicDataRead': ['DynamicDataRead'], 'autoFillAvailableFields': ['AutoFillAvailableFields'], 'fields': ['Field'], 'calculatedFields': ['CalculatedField'], 'parameters': ['Parameter'], 'keyType': ['KeyType'], 'keyFields': ['KeyField'], 'mainTable': ['MainTable'], 'getInvisibleFieldPresentations': ['GetInvisibleFieldPresentations'], 'autoSaveUserSettings': ['AutoSaveUserSettings'], 'listSettings': ['ListSettings']})
DL_LIST_PARTS = CIDict({'filter': 'filter', 'dataParameters': 'dataParameters', 'order': 'order', 'conditionalAppearance': 'conditionalAppearance'})

# Порядок детей — как пишут эмиттеры (он же платформенный). Settings динамического списка — после Columns.
SECTION_CHILD_ORDER = {
    'Attribute': ['Title', 'Type', 'Settings', 'MainAttribute', 'View', 'Edit', 'SavedData', 'Save', 'FillCheck', 'UseAlways', 'FunctionalOptions', 'Columns', 'Settings#DynamicList'],
    'Column': ['Title', 'Type', 'FillCheck', 'FunctionalOptions', 'View', 'Edit'],
    'Command': ['Title', 'ToolTip', 'Use', 'Shortcut', 'Picture', 'Action', 'FunctionalOptions', 'Representation', 'ModifiesSavedData', 'CurrentRowUse', 'AssociatedTableElementId'],
    'Parameter': ['Type', 'KeyParameter'],
    # Настройки динамического списка — порядок корпуса (ERP, БП, УТ); KeyField и MainTable вместе не встречаются — как в эмиттере
    'ListSettings': ['filter', 'dataParameters', 'order', 'conditionalAppearance', 'item', 'itemsViewMode', 'itemsUserSettingID', 'itemsUserSettingPresentation'],
    'Settings': ['AutoFillAvailableFields', 'ManualQuery', 'DynamicDataRead', 'QueryText', 'Field', 'CalculatedField', 'Parameter', 'KeyType', 'KeyField', 'MainTable', 'AutoSaveUserSettings', 'GetInvisibleFieldPresentations', 'ListSettings'],
}


def get_section_child_rank(parent_tag, child):
    ln = local_name(child)
    if ln == 'Settings' and child.get(f"{{{XSI_NS}}}type") == 'DynamicList':
        ln = 'Settings#DynamicList'
    order = SECTION_CHILD_ORDER.get(parent_tag, [])
    return order.index(ln) if ln in order else -1


def insert_section_child(parent, child, indent=None):
    if not indent:
        indent = get_child_indent(parent)
    rank = get_section_child_rank(local_name(parent), child)
    ref = None
    for c in parent:
        if not _is_el(c):
            continue
        if get_section_child_rank(local_name(parent), c) > rank:
            ref = c
            break
    insert_node_at(parent, child, ref, indent)


def new_dsl_spec(h):
    return ci_json(json.loads(json.dumps(h, ensure_ascii=False)))


# Узел секции по имени (имена в 1С регистронезависимы)
def find_section_item(section, tag, name):
    for n in root.findall(f"f:{section}/f:{tag}", NS):
        if (n.get('name') or '').lower() == name.lower():
            return n
    return None


def test_main_attribute(node):
    m = node.find("f:MainAttribute", NS)
    return m is not None and (m.text or '').strip() == 'true'


# Вид реквизита: таблица (свои колонки), динамический список или прочее
def get_attr_kind(node):
    ts = [(t.text or '').strip() for t in node.findall("f:Type/v8:Type", NS)]
    if len(ts) == 1 and ts[0] in ('v8:ValueTable', 'v8:ValueTree'):
        return 'table'
    if len(ts) == 1 and ts[0] == 'cfg:DynamicList':
        return 'dynlist'
    return 'scalar'


# Тип для вывода — в записи DSL: string(150), decimal(15,2), CatalogRef.X, A | B
def format_type_node(t):
    tys = [] if t is None else [c for c in t if _is_el(c) and etree.QName(c.tag).namespace == V8_NS and local_name(c) in ('Type', 'TypeSet', 'TypeId')]
    if not tys:
        return '(no type)'
    parts = []
    for ty in tys:
        v = re.sub(r'^(cfg|v8|xs|d\d+p\d+):', '', (ty.text or '').strip())
        if v == 'string':
            l = t.find("v8:StringQualifiers/v8:Length", NS)
            if l is not None and (l.text or '').strip() != '0':
                v = f"string({(l.text or '').strip()})"
        elif v == 'decimal':
            d = t.find("v8:NumberQualifiers/v8:Digits", NS)
            f = t.find("v8:NumberQualifiers/v8:FractionDigits", NS)
            if d is not None:
                v = f"decimal({(d.text or '').strip()},{(f.text or '').strip() if f is not None else '0'})"
        elif v == 'dateTime':
            df = t.find("v8:DateQualifiers/v8:DateFractions", NS)
            if df is not None:
                v = {'Date': 'date', 'Time': 'time', 'DateTime': 'dateTime'}.get((df.text or '').strip())
        parts.append(v)
    return ' | '.join(str(p) for p in parts)


# Пробы эмиттеров form-compile: узел, каким его пишет создание формы, — с отступами места назначения
def get_attr_probe(spec, attr_indent):
    ind = attr_indent[1:] if len(attr_indent) > 0 else ''
    wrap = invoke_section_emit(lambda lines: emit_attributes(lines, [spec], ind), normalize=True)[0]
    return wrap.find("f:Attribute", NS)


def get_column_probe(spec, attr_name):
    a = get_attr_probe(new_dsl_spec({'name': attr_name, 'title': '', 'type': 'ValueTable', 'columns': [spec]}), "\t\t")
    return a.find("f:Columns/f:Column", NS)


def get_command_probe(spec):
    wrap = invoke_section_emit(lambda lines: emit_commands(lines, [spec], '\t'), normalize=True)[0]
    return wrap.find("f:Command", NS)


def get_parameter_probe(spec):
    wrap = invoke_section_emit(lambda lines: emit_parameters(lines, [spec], '\t'))[0]
    return wrap.find("f:Parameter", NS)


# Теги ключа: у узла снимаются, из пробы встают на своё место (в пробе нет — так и остаётся: false, null)
def set_section_tags(target, probe, tags):
    # Отступ детей — до снятия тегов: без детей у узла остаётся только закрывающий перевод строки
    ci = get_child_indent(target)
    for t in tags:
        for x in list(target.findall(f"f:{t}", NS)):
            remove_node_with_ws(x)
    if probe is None:
        return
    for t in tags:
        for pn in list(probe.findall(f"f:{t}", NS)):
            old = get_node_indent(pn)
            remove_node_with_ws(pn)
            insert_section_child(target, pn, ci)
            set_subtree_indent(pn, old, ci)


def format_set_value(v):
    if v is None:
        return 'null'
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (str, int, float)):
        return str(v)
    return json.dumps(v, ensure_ascii=False, separators=(',', ':'))


# Общий ход set: ключи — по тегам; на каждый тег одна проба со всеми его ключами. probe_of — проба по
# ключам тега, x — что ей нужно знать об узле (имя, отступ)
def set_section_node(node, props, key_tags, probe_of, x, label, c):
    global section_changed
    by_tag = {}
    for k, v in props:
        by_tag.setdefault(key_tags[k], []).append((k, v))
    for tag, ps in by_tag.items():
        given = [(k, v) for k, v in ps if v is not None]
        probe = None
        if given:
            probe = probe_of(dict(given), x)
        elif tag == 'Title' and x.get('AutoTitle'):
            # умолчание заголовка — как при добавлении: из имени
            probe = probe_of({'#auto': True}, x)
        before_type = format_type_node(node.find("f:Type", NS)) if tag == 'Type' else None
        set_section_tags(node, probe, [tag])
        if tag == 'Type':
            change_log.append(f"  ~ {label}: type {before_type} → {format_type_node(node.find('f:Type', NS))}")
        else:
            shown = ', '.join(f"{k} сброшено" if v is None else f"{k}={format_set_value(v)}" for k, v in ps)
            change_log.append(f"  ~ {label}: {shown}")
        section_changed += 1


def assert_set_keys(props, key_tags, c, rename_hint):
    for k, _ in props:
        if k.lower() == 'name':
            fail(f"{c}: имя через set не меняется — переименование: {rename_hint}")
        if k not in key_tags:
            allowed = sorted(set(key_tags.keys()), key=str.lower)
            fail(f"{c}: неизвестный ключ '{k}'; допустимы: {', '.join(allowed)}")


def _set_targets(op):
    v = op.get('set')
    items = v if isinstance(v, list) else [v]
    return [str(x) for x in items if x is not None and str(x) != '']


# Колонка по пути: Таблица.Колонка — своя колонка реквизита-таблицы; Объект.ТЧ.Колонка — доп. колонка
# табличной части (группа AdditionalColumns table="Объект.ТЧ")
def resolve_column_path(path, c):
    segs = path.split('.')
    if len(segs) < 2 or any(not s for s in segs):
        fail(f"{c}: путь колонки — Таблица.Колонка или Объект.ТабличнаяЧасть.Колонка")
    attr = find_section_item('Attributes', 'Attribute', segs[0])
    if attr is None:
        fail(f"{c}: реквизит '{segs[0]}' не найден в форме")
    col_name = segs[-1]
    cols = attr.find("f:Columns", NS)
    kind = get_attr_kind(attr)
    if kind == 'dynlist':
        fail(f"{c}: у динамического списка колонок нет — поля задаёт запрос (set + settings)")
    if len(segs) == 2:
        if kind != 'table':
            fail(f"{c}: у '{segs[0]}' нет своих колонок; доп. колонка табличной части — путь {segs[0]}.ТабличнаяЧасть.Колонка")
        container = cols
        table = None
    else:
        table = '.'.join(segs[:-1])
        container = None
        if cols is not None:
            for g in cols.findall("f:AdditionalColumns", NS):
                if (g.get('table') or '').lower() == table.lower():
                    container = g
                    break
    col = None
    if container is not None:
        for x in container.findall("f:Column", NS):
            if (x.get('name') or '').lower() == col_name.lower():
                col = x
                break
    return {'Attr': attr, 'Container': container, 'Table': table, 'Name': col_name, 'Column': col, 'Columns': cols, 'Segs': segs, 'Kind': kind}


# Табличные части объекта формы — из его описания рядом (<Объект>.xml над Forms); нет описания — None
def get_object_tabular_sections():
    d = os.path.dirname(resolved_form_path)
    for _ in range(3):
        d = os.path.dirname(d)
        if not d:
            return None
    xml = d + '.xml'
    if not os.path.exists(xml):
        return None
    with open(xml, encoding='utf-8-sig', errors='replace') as fh:
        t = fh.read()
    return re.findall(r'<TabularSection uuid="[^"]*">[\s\S]*?<Properties>\s*<Name>([^<]+)</Name>', t)


# Новая группа доп. колонок: путь таблицы — от колонки-таблицы реквизита или табличной части объекта.
# Что можно проверить по форме и описанию объекта — проверяется; остальное проверит платформа при загрузке.
def assert_additional_table(r, c):
    segs = r['Segs']
    an = r['Attr'].get('name')
    if r['Kind'] == 'table':
        # Каждый уровень пути — колонка-таблица предыдущего (в корпусе только ValueTable/ValueTree)
        level = r['Columns']
        for k in range(1, len(segs) - 1):
            prefix = '.'.join(segs[:k])
            if k > 1:
                level = None
                for g in r['Columns'].findall("f:AdditionalColumns", NS):
                    if (g.get('table') or '').lower() == prefix.lower():
                        level = g
                        break
                if level is None:
                    fail(f"{c}: вложенной таблицы '{prefix}' в форме нет — сначала добавь её колонки")
            owner = None
            if level is not None:
                for x in level.findall("f:Column", NS):
                    if (x.get('name') or '').lower() == segs[k].lower():
                        owner = x
                        break
            if owner is None:
                fail(f"{c}: у '{prefix}' нет колонки '{segs[k]}' — путь вложенной таблицы идёт от колонки реквизита")
            ot = [(t.text or '').strip() for t in owner.findall("f:Type/v8:Type", NS)]
            if len(ot) != 1 or ot[0] not in ('v8:ValueTable', 'v8:ValueTree'):
                fail(f"{c}: колонка '{prefix}.{segs[k]}' — не таблица значений, вложенных колонок у неё нет")
        return
    if len(segs) == 3 and test_main_attribute(r['Attr']) and not is_extension:
        ts = get_object_tabular_sections()
        if ts is not None:
            if segs[1].lower() not in [x.lower() for x in ts]:
                fail(f"{c}: у объекта нет табличной части '{segs[1]}'" + (f"; есть: {', '.join(ts)}" if ts else ""))
            return
    warn_log.append(f"[WARN] new additional columns of '{r['Table']}' — the table path is not checked here; the platform rejects a wrong one at load")


def invoke_attr_set(op, idx):
    ctx = f"attributes[{idx}] set"
    targets = _set_targets(op)
    if not targets:
        fail(f"{ctx}: укажи имя реквизита (колонку — путём Таблица.Колонка) или список имён")
    props = [(k, v) for k, v in op.items() if k.lower() != 'set']
    if not props:
        fail(f"{ctx}: не указано, что менять")
    for t in targets:
        c = f"{ctx} '{t}'"
        if '.' in t:
            r = resolve_column_path(t, c)
            if r['Column'] is None:
                fail(f"{c}: колонка не найдена")
            if test_borrowed(r['Attr'].get('name'), 'attribute'):
                fail(f"{c}: колонка заимствованного реквизита — её свойства задаёт исходная форма")
            assert_set_keys(props, COL_KEY_TAGS, c, f'{{ "rename": "{t}", "to": "НовоеИмя" }}')
            for k, v in props:
                if k.lower() == 'type' and (v is None or str(v) == ''):
                    fail(f"{c}: тип обязателен — укажи новый")

            def col_probe(h, x):
                h['name'] = x['Col']
                return get_column_probe(new_dsl_spec(h), x['Attr'])
            set_section_node(r['Column'], props, COL_KEY_TAGS, col_probe, {'Col': r['Column'].get('name'), 'Attr': r['Attr'].get('name')}, t, c)
            continue
        node = find_section_item('Attributes', 'Attribute', t)
        if node is None:
            fail(f"{c}: реквизит не найден в форме")
        name = node.get('name')
        if test_borrowed(name, 'attribute'):
            fail(f"{c}: заимствованный реквизит — его свойства задаёт исходная форма")
        for k, _ in props:
            if k.lower() in ('columns', 'additionalcolumns'):
                fail(f'{c}: колонки задаются путём: {{ "name": "{name}.Колонка", … }} — добавить, {{ "set": "{name}.Колонка", … }} — изменить, {{ "remove": "{name}.Колонка" }} — удалить')
            if k.lower() == 'main':
                fail(f"{c}: основной реквизит через set не назначается")
        assert_set_keys(props, ATTR_KEY_TAGS, c, f'{{ "rename": "{name}", "to": "НовоеИмя" }}')
        kind = get_attr_kind(node)
        is_main = test_main_attribute(node)
        settings_op = [(k, v) for k, v in props if k.lower() == 'settings']
        rest = [(k, v) for k, v in props if k.lower() != 'settings']
        for k, v in rest:
            tag = ATTR_KEY_TAGS[k]
            if k.lower() == 'type':
                if v is None or str(v) == '':
                    fail(f"{c}: тип обязателен — укажи новый")
                if is_main:
                    fail(f"{c}: тип основного реквизита не меняется — он задаёт, что редактирует форма")
            if tag == 'Settings' and kind == 'dynlist':
                fail(f"{c}: '{k}' к динамическому списку не применимо — его настройки меняет settings")
        ind = get_node_indent(node)
        if rest:
            type_op = [v for k, v in rest if k.lower() == 'type']
            if type_op:
                pt = get_attr_probe(new_dsl_spec({'name': name, 'title': '', 'type': type_op[0]}), ind)
                nk = get_attr_kind(pt)
                if nk != kind:
                    what = {'table': 'таблица значений/дерево', 'dynlist': 'динамический список', 'scalar': 'значение'}
                    fail(f"{c}: тип меняет вид реквизита ({what[kind]} → {what[nk]}) — колонки, настройки и привязанные элементы не переносятся; такой реквизит удаляют и добавляют заново")

            def attr_probe(h, x):
                h['name'] = x['Name']
                if '#auto' in h:
                    del h['#auto']
                elif not any(k.lower() == 'title' for k in h):
                    h['title'] = ''
                return get_attr_probe(new_dsl_spec(h), x['Ind'])
            set_section_node(node, rest, ATTR_KEY_TAGS, attr_probe, {'Name': name, 'Ind': ind, 'AutoTitle': not is_main}, name, c)
        if settings_op:
            set_dyn_list_settings(node, settings_op[0][1], ind, c)


# Настройки динамического списка: перевыпускаются только переданные части (запрос, основная таблица,
# поля…); остальное — в том числе пользовательские настройки списка — остаётся
def set_dyn_list_settings(node, v, ind, c):
    global section_changed
    name = node.get('name')
    if get_attr_kind(node) != 'dynlist':
        fail(f"{c}: settings — настройки динамического списка, а '{name}' не динамический список")
    if not isinstance(v, dict) or not v:
        fail(f'{c}: settings — объект с меняемыми настройками, напр. {{ "query": "…" }}')
    keys = list(v.keys())
    for k in keys:
        if k not in DL_KEY_TAGS and k not in DL_LIST_PARTS:
            allowed = sorted(list(DL_KEY_TAGS.keys()) + list(DL_LIST_PARTS.keys()), key=str.lower)
            fail(f"{c}: settings — неизвестный ключ '{k}'; допустимы: {', '.join(allowed)}")
    parts = [k for k in keys if k in DL_LIST_PARTS]
    has_ls = any(k.lower() == 'listsettings' for k in keys)
    if parts and has_ls:
        fail(f"{c}: settings — listSettings целиком или {', '.join(parts)} по частям, не вместе")
    target = None
    for s in node.findall("f:Settings", NS):
        if s.get(f"{{{XSI_NS}}}type") == 'DynamicList':
            target = s
            break
    if target is None:
        fail(f"{c}: у '{name}' нет настроек динамического списка")
    with_ = get_attr_probe(new_dsl_spec({'name': name, 'title': '', 'settings': v}), ind).find("f:Settings", NS)
    without = get_attr_probe(new_dsl_spec({'name': name, 'title': '', 'settings': {'_': None}}), ind).find("f:Settings", NS)
    # Теги — по ключам (значение, равное умолчанию, тоже записывается) и всё, что проба меняет помимо
    # них; пользовательские настройки списка — только переданными частями
    d = get_probe_diff(without, with_)
    tags = []
    for k in keys:
        if k in DL_KEY_TAGS:
            tags.extend(DL_KEY_TAGS[k])
    for t in d['Tags']:
        if t != 'ListSettings' or has_ls:
            tags.append(t)
    tags = list(dict.fromkeys(tags))
    labels = list(tags)
    if tags:
        set_section_tags(target, with_, tags)
    if parts:
        tls = target.find("f:ListSettings", NS)
        pls = with_.find("f:ListSettings", NS)
        if tls is None or get_first_element_child(tls) is None:
            set_section_tags(target, with_, ['ListSettings'])
            labels.append('ListSettings')
        else:
            ci = get_child_indent(tls)
            for k in parts:
                ln = DL_LIST_PARTS[k]
                for x in list(tls.findall(f"dcsset:{ln}", NS)):
                    remove_node_with_ws(x)
                for pn in list(pls.findall(f"dcsset:{ln}", NS)):
                    old = get_node_indent(pn)
                    remove_node_with_ws(pn)
                    insert_section_child(tls, pn, ci)
                    set_subtree_indent(pn, old, ci)
                labels.append(f"ListSettings/{ln}")
    change_log.append(f"  ~ {name}: settings.{', settings.'.join(keys)} → {', '.join(labels)}")
    section_changed += 1


# Новый реквизит формы — как в form-compile; id — из пула формы
def add_form_attribute(attr, idx):
    ctx = f"attributes[{idx}] '{attr.get('name')}'"
    assert_op_keys(attr, ATTR_KEYS, ctx)
    cols_in = attr.get('columns')
    for col in (cols_in if isinstance(cols_in, list) else ([cols_in] if cols_in else [])):
        if isinstance(col, dict):
            assert_op_keys(col, COL_KEYS, f"{ctx} column '{col.get('name')}'")
    add_in = attr.get('additionalColumns')
    for g in (add_in if isinstance(add_in, list) else ([add_in] if add_in else [])):
        if not isinstance(g, dict):
            continue
        assert_op_keys(g, ['table', 'columns'], f"{ctx} additionalColumns")
        gc = g.get('columns')
        for col in (gc if isinstance(gc, list) else ([gc] if gc else [])):
            if isinstance(col, dict):
                assert_op_keys(col, COL_KEYS, f"{ctx} additionalColumns '{g.get('table')}' column '{col.get('name')}'")
    attrs_section = get_or_create_root_section('Attributes')
    if attr.get("columns"):
        dsl_col_names = set()
        for col in attr["columns"]:
            _assert_edit_unique(str(col["name"]), dsl_col_names, f"column name of '{attr['name']}'")
    for a in attrs_section.findall("f:Attribute", NS):
        if (a.get('name') or '').lower() == str(attr['name']).lower():
            print(f"[ERROR] Attribute '{attr['name']}' already exists in form — attribute names must be unique; to change it: {{ \"set\": \"{attr['name']}\", … }}")
            sys.exit(1)
    if get_dsl_bool(attr, ['main'], False):
        for m in attrs_section.findall("f:Attribute/f:MainAttribute", NS):
            if (m.text or '').strip() == 'true':
                fail(f"attributes: '{attr['name']}' — у формы уже есть основной реквизит '{m.getparent().get('name')}'")
    attr_child_indent = get_child_indent(attrs_section)
    # Реквизиты пишет эмиттер form-compile (все его ключи); id — из пулов формы
    wrap = invoke_section_emit(lambda lines: emit_attributes(lines, [attr], '\t'), normalize=True)[0]
    for node in list(wrap.findall("f:Attribute", NS)):
        attr_id = new_attr_id()
        node.set('id', str(attr_id))
        col_id = 1
        for col in node.iterfind(".//f:Column", NS):
            col.set('id', str(col_id))
            col_id += 1
        wrap.remove(node)
        node.tail = None
        # Условное оформление — последнее в Attributes: реквизит встаёт перед ним
        ca_node = attrs_section.find("f:ConditionalAppearance", NS)
        if ca_node is not None:
            insert_node_at(attrs_section, node, ca_node, attr_child_indent)
        else:
            insert_into_container(attrs_section, node, None, attr_child_indent)
        added_attrs.append(f"  + {node.get('name')}: {format_type_node(node.find('f:Type', NS))} (id={attr_id})")
        add_attr_collision_warnings(node.get('name'))


# Новая колонка существующего реквизита: { "name": "Таблица.Колонка" } / { "name": "Объект.ТЧ.Колонка" }.
# id — следующий за наибольшим id колонок реквизита: Конфигуратор нумерует колонки внутри реквизита.
def add_attr_column(op, idx):
    path = str(op.get('name'))
    c = f"attributes[{idx}] '{path}'"
    assert_op_keys(op, [k for k in COL_KEYS if k != 'useAlways'], c)
    if not op.get('type'):
        fail(f"{c}: укажи тип колонки (type)")
    r = resolve_column_path(path, c)
    if r['Column'] is not None:
        fail(f'{c}: колонка уже есть; изменить: {{ "set": "{path}", … }}')
    if test_borrowed(r['Attr'].get('name'), 'attribute'):
        fail(f"{c}: заимствованный реквизит — его колонки задаёт исходная форма")
    attr = r['Attr']
    cols = r['Columns']
    if cols is None:
        cols = etree.Element(f"{{{FORM_NS}}}Columns")
        insert_section_child(attr, cols)
    container = r['Container']
    if container is None and r['Table'] is not None:
        assert_additional_table(r, c)
        container = etree.Element(f"{{{FORM_NS}}}AdditionalColumns")
        container.set('table', r['Table'])
        insert_node_at(cols, container, None, get_child_indent(cols))
    h = {k: v for k, v in op.items()}
    h['name'] = r['Name']
    col = get_column_probe(new_dsl_spec(h), attr.get('name'))
    mx = 0
    for x in attr.iterfind(".//f:Column", NS):
        try:
            n = int(x.get('id') or '')
        except ValueError:
            continue
        if n > mx:
            mx = n
    col.set('id', str(mx + 1))
    old = get_node_indent(col)
    remove_node_with_ws(col)
    if container is None:
        # Своя колонка — перед группами доп. колонок
        ref = cols.find("f:AdditionalColumns", NS)
        insert_node_at(cols, col, ref, get_child_indent(cols))
    else:
        insert_node_at(container, col, None, get_child_indent(container))
    set_subtree_indent(col, old, get_node_indent(col))
    added_attrs.append(f"  + {path}: {format_type_node(col.find('f:Type', NS))} (id={mx + 1})")


# Удаление колонки: элементы на ней — ошибка, как у реквизита; её поля в сохранении и «всегда
# использовать» реквизита уходят вместе с ней (иначе платформа не загрузит форму)
def remove_attr_column(path, idx):
    global removed_count
    c = f"attributes[{idx}] remove '{path}'"
    r = resolve_column_path(path, c)
    if r['Column'] is None:
        fail(f"{c}: колонка не найдена")
    attr_name = r['Attr'].get('name')
    if test_borrowed(attr_name, 'attribute'):
        fail(f"{c}: колонка заимствованного реквизита — платформа не даёт удалять её в расширении")
    full = f"{r['Table']}.{r['Name']}" if r['Table'] is not None else f"{attr_name}.{r['Name']}"

    def is_path(t):
        return t.lower() == full.lower() or t.lower().startswith(full.lower() + ".")

    users = []
    for s in get_element_scopes():
        for t in s.iterdescendants():
            if _is_el(t) and local_name(t).endswith('DataPath') and is_path(_text(t)):
                o = get_owner_element(t)
                if o is not None:
                    users.append(f"{o.get('name')} ({local_name(t)})")
    ca = _form_ca()
    if ca is not None:
        for t in ca.iterdescendants():
            if not _is_el(t) or etree.QName(t.tag).namespace != DCSSET_NS or local_name(t) not in ('left', 'right'):
                continue
            xt = t.get(f"{{{XSI_NS}}}type") or ""
            if xt.endswith(':Field') and is_path(_text(t)):
                users.append(f"условное оформление (отбор по {_text(t)})")
    if users:
        fail(f"{c}: к колонке привязаны: {'; '.join(_uniq(users))} — удали или перепривяжи их раньше (elements выполняются до attributes)")
    # Вложенные доп. колонки колонки-таблицы уходят вместе с ней (элементы на них — уже в проверке выше)
    for g in list(r['Attr'].findall("f:Columns/f:AdditionalColumns", NS)):
        gt = g.get('table') or ''
        if is_path(gt):
            remove_node_with_ws(g)
            remove_log.append(f"  - доп. колонки {gt}")
    for f in list(r['Attr'].findall("f:Save/f:Field", NS)) + list(r['Attr'].findall("f:UseAlways/f:Field", NS)):
        if is_path(_text(f).lstrip('~')):
            box = f.getparent()
            remove_node_with_ws(f)
            if get_first_element_child(box) is None:
                remove_node_with_ws(box)
            remove_log.append(f"  - {local_name(box)}/Field {_text(f)}")
    container = r['Column'].getparent()
    remove_node_with_ws(r['Column'])
    if get_first_element_child(container) is None:
        if local_name(container) == 'Columns':
            remove_node_with_ws(container)
        else:
            for ch in list(container):
                container.remove(ch)
            container.text = None
    remove_log.append(f"  - колонка {path}")
    removed_count += 1
    add_module_candidates(f"column '{path}' removed — Module.bsl may still refer to it, check these lines:", rf"\.\s*{re.escape(r['Name'])}(?![\wА-Яа-яЁё])")


# Строки модуля, где возможно обращение (к колонке — через строку таблицы, надёжно не найти): в отчёт
def add_module_candidates(header, pattern):
    scan = get_module_scan()
    if not scan["Exists"]:
        return
    hits = [i + 1 for i, l in enumerate(scan["Code"]) if re.search(pattern, l, re.I)]
    if not hits:
        return
    warn_log.append(f"[WARN] {header}")
    for l in hits:
        warn_log.append(f"  {format_module_line(l)}")


def format_module_line(l):
    global module_outline
    scan = get_module_scan()
    if module_outline is None:
        module_outline = get_module_outline(scan["Code"])
    m = ''
    for p in module_outline['procs']:
        if p['start'] <= l <= p['end']:
            m = f" [{p['name']}]"
            break
    return f"Module.bsl:{l}{m}: {scan['Lines'][l - 1].strip()}"


def invoke_cmd_set(op, idx):
    ctx = f"commands[{idx}] set"
    targets = _set_targets(op)
    if not targets:
        fail(f"{ctx}: укажи имя команды или список имён")
    props = [(k, v) for k, v in op.items() if k.lower() != 'set']
    if not props:
        fail(f"{ctx}: не указано, что менять")
    for t in targets:
        c = f"{ctx} '{t}'"
        node = find_section_item('Commands', 'Command', t)
        if node is None:
            fail(f"{c}: команда не найдена в форме")
        name = node.get('name')
        assert_set_keys(props, CMD_KEY_TAGS, c, f'{{ "rename": "{name}", "to": "НовоеИмя" }}')
        names = [k.lower() for k, _ in props]
        if 'calltype' in names and not ('action' in names or 'actions' in names):
            fail(f"{c}: callType задаётся вместе с action")
        if 'loadtransparent' in names and 'picture' not in names:
            fail(f"{c}: loadTransparent задаётся вместе с picture")
        if 'action' in names or 'actions' in names:
            old_acts = [(a.text or '').strip() for a in node.findall("f:Action", NS)]
            acts = op.get('actions')
            acts = acts if isinstance(acts, list) else ([acts] if acts else [])
            new_acts = [str(x) for x in [op.get('action')] + [a.get('handler') if isinstance(a, dict) else None for a in acts] if x]
            add_left_handlers([a for a in old_acts if a not in new_acts])

        def cmd_probe(h, x):
            h['name'] = x['Name']
            if '#auto' in h:
                del h['#auto']
            elif not any(k.lower() == 'title' for k in h):
                h['title'] = ''
            return get_command_probe(new_dsl_spec(h))
        # В расширении новый обработчик без callType — с видом вызова прежнего (иначе эмиттер поставит Before)
        tp = list(props)
        if is_extension and 'action' in names and 'calltype' not in names:
            acts = node.findall("f:Action", NS)
            if len(acts) == 1 and acts[0].get('callType') is not None:
                tp.append(('callType', acts[0].get('callType')))
        set_section_node(node, tp, CMD_KEY_TAGS, cmd_probe, {'Name': name, 'AutoTitle': True}, f"команда {name}", c)


def invoke_param_set(op, idx):
    ctx = f"parameters[{idx}] set"
    targets = _set_targets(op)
    if not targets:
        fail(f"{ctx}: укажи имя параметра или список имён")
    props = [(k, v) for k, v in op.items() if k.lower() != 'set']
    if not props:
        fail(f"{ctx}: не указано, что менять")
    for t in targets:
        c = f"{ctx} '{t}'"
        node = find_section_item('Parameters', 'Parameter', t)
        if node is None:
            fail(f"{c}: параметр не найден в форме")
        name = node.get('name')
        if test_borrowed(name, 'parameter'):
            fail(f"{c}: заимствованный параметр — его задаёт исходная форма")
        assert_set_keys(props, PARAM_KEY_TAGS, c, f'{{ "rename": "{name}", "to": "НовоеИмя" }}')
        for k, v in props:
            if k.lower() == 'type' and (v is None or str(v) == ''):
                fail(f"{c}: тип обязателен — укажи новый")

        def param_probe(h, x):
            h['name'] = x['Name']
            return get_parameter_probe(new_dsl_spec(h))
        set_section_node(node, props, PARAM_KEY_TAGS, param_probe, {'Name': name}, f"параметр {name}", c)


# ── 9g. Переименование: ссылки в форме, модуль, коллизии имён ──

module_methods = None
module_dirty = False
module_log = []
NO_CTX_DIRECTIVE = r'^\s*&\s*(НаСервереБезКонтекста|НаКлиентеНаСервереБезКонтекста|AtServerNoContext|AtClientAtServerNoContext)(?!\w)'


# Методы модуля: границы, без контекста ли (реквизиты формы там не видны), параметры
def get_module_methods():
    global module_methods
    if module_methods is not None:
        return module_methods
    scan = get_module_scan()
    m = {'Mask': scan['Mask'], 'Lits': [x for x in scan['Literals'] if x['Col'] >= 0]}
    outline = get_module_outline(m['Mask'])
    methods = []
    for p in outline['procs']:
        no_ctx = False
        hdr = p['start'] - 1
        for k in range(p['start'] - 1, p['end']):
            l = m['Mask'][k]
            if re.match(r'^\s*&', l):
                if re.search(NO_CTX_DIRECTIVE, l, re.I):
                    no_ctx = True
                continue
            hdr = k
            break
        sig = ''
        k = hdr
        while k < p['end']:
            sig += ' ' + m['Mask'][k]
            if ')' in sig:
                break
            k += 1
        params = []
        mm = re.search(r'\(([^)]*)\)', sig)
        if mm:
            for x in mm.group(1).split(','):
                x = re.sub(r'^\s*(Знач|Val)\s+', '', x, flags=re.I).split('=')[0].strip()
                if x:
                    params.append(x)
        methods.append({'name': p['name'], 'start': p['start'], 'end': p['end'], 'header': hdr + 1, 'noCtx': no_ctx, 'params': params})
    module_methods = {'Mask': m['Mask'], 'Lits': m['Lits'], 'Methods': methods, 'Vars': None}
    return module_methods


def get_method_at(mm, line):
    for x in mm['Methods']:
        if x['start'] <= line <= x['end']:
            return x
    return None


# Обращения к имени в модуле — с позициями для правки. Реквизит: имя не после точки или после
# ЭтаФорма./ЭтотОбъект. (в методах без контекста реквизитов нет); строкой — в известных вызовах.
# Команда и параметр: Команды.Имя / Параметры.Имя.
def find_module_spans(name, kind):
    scan = get_module_scan()
    if not scan["Exists"]:
        return []
    mm = get_module_methods()
    n = re.escape(name)
    # Метод, где имя объявлено локально (Перем, параметр), — там это не реквизит. Команды./Параметры. —
    # коллекции формы только в методе с контекстом, где это слово не локальное
    local_names = find_module_decl(name)['Locals'] if kind == 'attribute' else {}
    coll_words = ['Команды', 'Commands'] if kind == 'command' else ['Параметры', 'Parameters']
    coll_local = set()
    if kind != 'attribute':
        for w in coll_words:
            d = find_module_decl(w)
            coll_local.update(d['Locals'].keys())
            for l in d['Assigns']:
                mt = get_method_at(mm, l)
                if mt is not None:
                    coll_local.add(mt['name'])
    spans = []
    for i, code in enumerate(mm['Mask']):
        if name.lower() not in code.lower():
            continue
        meth = get_method_at(mm, i + 1)
        if kind == 'attribute':
            if meth is not None and meth['noCtx']:
                continue
            for m in re.finditer(rf"(?<!\w){n}(?!\w)", code, re.I):
                before = code[:m.start()]
                qual = False
                if re.search(r'\.\s*$', before):
                    if not re.search(r'(?<![\w.])(ЭтаФорма|ЭтотОбъект|ThisForm|ThisObject)\s*\.\s*$', before, re.I):
                        continue
                    qual = True
                if not qual and meth is not None and meth['name'] in local_names:
                    continue
                spans.append({'Line': i + 1, 'Col': m.start(), 'Len': m.end() - m.start(), 'Method': meth, 'Qualified': qual, 'Doubtful': False})
        else:
            coll = '|'.join(coll_words)
            doubt = meth is not None and (meth['noCtx'] or meth['name'] in coll_local)
            for m in re.finditer(rf"(?<!\w)(?:{coll})\s*\.\s*({n})(?!\w)", code, re.I):
                spans.append({'Line': i + 1, 'Col': m.start(1), 'Len': m.end(1) - m.start(1), 'Method': meth, 'Qualified': True, 'Doubtful': doubt})
    if kind == 'attribute':
        for lit in mm['Lits']:
            t = lit['Text']
            if (t.lower() == name.lower() or t.lower().startswith(name.lower() + '.')) and re.search(ATTR_LITERAL_CONTEXT, lit['Prefix'], re.I):
                lm = get_method_at(mm, lit['Line'])
                spans.append({'Line': lit['Line'], 'Col': lit['Col'], 'Len': len(name), 'Method': lm, 'Qualified': True, 'Doubtful': lm is not None and lm['noCtx']})
    return spans


# Объявления Перем по операторам (в строке их может быть несколько, оператор — на несколько строк):
# имя и строка, где оно стоит
def get_var_declarations(mask):
    text = '\n'.join(mask)
    starts = []
    acc = 0
    for l in mask:
        starts.append(acc)
        acc += len(l) + 1
    out = []
    for m in re.finditer(r'(?:^|;)\s*(?:&[^\s;]+\s+)*(?:Перем|Var)\s+([^;]*)', text, re.I | re.M):
        off = m.start(1)
        for part in m.group(1).split(','):
            nm = re.sub(r'\s+(Экспорт|Export)\s*$', '', part, flags=re.I).strip()
            if nm:
                pos = off + part.index(nm)
                out.append({'Name': nm, 'Line': bisect.bisect_right(starts, pos)})
            off += len(part) + 1
    return out


# Где имя объявлено в модуле: переменная модуля, локальная (Перем, параметр) — по методам;
# присваивание без объявления в методе с контекстом (при реквизите с этим именем пишет в него)
def find_module_decl(name):
    r = {'ModuleVars': [], 'Locals': {}, 'Assigns': []}
    scan = get_module_scan()
    if not scan["Exists"]:
        return r
    mm = get_module_methods()
    n = re.escape(name)
    for x in mm['Methods']:
        if name.lower() in [p.lower() for p in x['params']]:
            r['Locals'][x['name']] = x['header']
    if mm['Vars'] is None:
        mm['Vars'] = get_var_declarations(mm['Mask'])
    for v in mm['Vars']:
        if v['Name'].lower() != name.lower():
            continue
        meth = get_method_at(mm, v['Line'])
        if meth is None:
            r['ModuleVars'].append(v['Line'])
        elif meth['name'] not in r['Locals']:
            r['Locals'][meth['name']] = v['Line']
    for i, code in enumerate(mm['Mask']):
        if not re.search(rf"(^|;)\s*{n}\s*=", code, re.I):
            continue
        meth = get_method_at(mm, i + 1)
        if meth is None or meth['noCtx'] or meth['name'] in r['Locals']:
            continue
        r['Assigns'].append(i + 1)
    return r


# Новое имя реквизита против модуля: переменная модуля с тем же именем — модуль не скомпилируется;
# присваивание без объявления начнёт писать в реквизит
def add_attr_collision_warnings(name):
    d = find_module_decl(name)
    for l in d['ModuleVars']:
        warn_log.append(f"[WARN] module variable '{name}' has the same name as the form attribute — the module will not compile (\"Переменная с указанным именем уже определена\"); rename the variable:")
        warn_log.append(f"  {format_module_line(l)}")
    if d['Assigns']:
        warn_log.append(f"[WARN] '{name}' is assigned without declaration — it was a local variable, now these lines write to the form attribute; declare it (Перем) or rename it if that is not intended:")
        for l in d['Assigns']:
            warn_log.append(f"  {format_module_line(l)}")
    return d


def test_module_utf8():
    path = os.path.join(os.path.dirname(resolved_form_path), "Form", "Module.bsl")
    try:
        with open(path, 'rb') as fh:
            fh.read().decode('utf-8')
        return True
    except UnicodeDecodeError:
        return False


# Правка модуля в памяти: вхождения заменяются по позициям; записывается после Form.xml
def edit_module_spans(spans, new):
    global module_methods, module_outline, module_dirty
    scan = get_module_scan()
    by_line = {}
    for s in spans:
        by_line.setdefault(s['Line'], []).append(s)
    for line, group in by_line.items():
        i = line - 1
        raw = scan['RawLines'][i]
        cr = raw.endswith('\r')
        text = raw.rstrip('\r')
        seen = set()
        for s in sorted(group, key=lambda x: x['Col'], reverse=True):
            if s['Col'] in seen:
                continue
            seen.add(s['Col'])
            text = text[:s['Col']] + new + text[s['Col'] + s['Len']:]
        module_log.append(f"  {format_module_line(i + 1)} → {text.strip()}")
        scan['RawLines'][i] = text + ('\r' if cr else '')
    scan['Raw'] = '\n'.join(scan['RawLines'])
    bsl = get_bsl_scan(scan['Raw'])
    scan['Lines'] = bsl['Lines']
    scan['Code'] = bsl['Code']
    scan['Mask'] = bsl['Mask']
    scan['Literals'] = bsl['Literals']
    module_methods = None
    module_outline = None
    module_dirty = True


def save_module_edits():
    if not module_dirty:
        return
    path = os.path.join(os.path.dirname(resolved_form_path), "Form", "Module.bsl")
    with open(path, 'rb') as fh:
        bom = fh.read(3) == b'\xef\xbb\xbf'
    with open(path, 'w', encoding='utf-8-sig' if bom else 'utf-8', newline='') as fh:
        fh.write(_module_scan['Raw'])


# Обращения из модуля к переименованному: с renameInModule — переписать, без — перечислить
def rename_in_module(old, new, kind, in_module):
    scan = get_module_scan()
    if not scan["Exists"]:
        return
    spans = find_module_spans(old, kind)
    doubt = [s for s in spans if s['Doubtful']]
    spans = [s for s in spans if not s['Doubtful']]
    skipped = []
    if kind == 'attribute':
        decl = add_attr_collision_warnings(new)
        # В методе, где новое имя — локальное, обращение по нему означало бы локальную
        if decl['Locals']:
            def is_skip(s):
                return not s['Qualified'] and s['Method'] is not None and s['Method']['name'] in decl['Locals']
            skipped = [s for s in spans if is_skip(s)]
            spans = [s for s in spans if not is_skip(s)]
    if spans and in_module and not test_module_utf8():
        warn_log.append("[WARN] Form module is not UTF-8 — references were not rewritten")
        in_module = False
    if spans:
        if in_module:
            edit_module_spans(spans, new)
        else:
            warn_log.append(f"[WARN] Module.bsl still refers to {kind} '{old}' — rename these to '{new}' (or add \"renameInModule\": true):")
            for l in sorted(set(s['Line'] for s in spans)):
                warn_log.append(f"  {format_module_line(l)}")
    if skipped:
        warn_log.append(f"[WARN] '{new}' is a local name in these methods — a renamed reference would point to the local; left as is: qualify it as ЭтаФорма.{new} or rename the local:")
        for l in sorted(set(s['Line'] for s in skipped)):
            warn_log.append(f"  {format_module_line(l)}")
    if doubt and kind != 'attribute':
        w = 'Команды' if kind == 'command' else 'Параметры'
        warn_log.append(f"[WARN] not rewritten — in these methods {w} is not the form's (no form context, or a local of that name); check these lines:")
        for l in sorted(set(s['Line'] for s in doubt)):
            warn_log.append(f"  {format_module_line(l)}")
    if kind == 'attribute':
        # Без контекста реквизит доступен только через переданную форму — не переписываем, показываем
        mm = get_module_methods()
        cand = []
        for i, code in enumerate(mm['Mask']):
            if old.lower() not in code.lower():
                continue
            meth = get_method_at(mm, i + 1)
            if meth is None or not meth['noCtx']:
                continue
            if re.search(rf"\.\s*{re.escape(old)}(?!\w)", code, re.I):
                cand.append(i + 1)
        # строкой — тоже не переписываем: без контекста это обычно поле списка, не реквизит
        cand = sorted(set(cand + [s['Line'] for s in doubt]))
        if cand:
            warn_log.append("[WARN] methods without form context were not rewritten — the form may be passed there as a parameter; check these lines:")
            for l in cand:
                warn_log.append(f"  {format_module_line(l)}")


# Путь от переименованного: Старое / Старое.X (и ~Старое…) → Новое…; не от него — None
def rename_path_text(t, old, new):
    pre = ''
    if t.startswith('~'):
        pre = '~'
        t = t[1:]
    if t.lower() == old.lower():
        return pre + new
    if t.lower().startswith(old.lower() + '.'):
        return pre + new + t[len(old):]
    return None


# Ссылки формы на путь: данные элементов, условное оформление, командный интерфейс, сохранение и
# «всегда использовать» реквизита, таблицы его доп. колонок
def rename_form_paths(old, new, attr_node):
    cnt = {}

    def hit(k):
        cnt[k] = cnt.get(k, 0) + 1

    for s in get_element_scopes():
        for t in list(s.iterdescendants()):
            if not _is_el(t) or not local_name(t).endswith('DataPath') or any(_is_el(c) for c in t):
                continue
            r = rename_path_text(_text(t), old, new)
            if r is not None:
                t.text = r
                hit(local_name(t))
    ca = _form_ca()
    if ca is not None:
        for t in list(ca.iterdescendants()):
            if not _is_el(t) or etree.QName(t.tag).namespace != DCSSET_NS or local_name(t) not in ('left', 'right'):
                continue
            if not (t.get(f"{{{XSI_NS}}}type") or '').endswith(':Field'):
                continue
            r = rename_path_text(_text(t), old, new)
            if r is not None:
                t.text = r
                hit('ConditionalAppearance')
    for t in root.findall("f:CommandInterface//f:Item/f:Attribute", NS):
        r = rename_path_text(_text(t), old, new)
        if r is not None:
            t.text = r
            hit('CommandInterface')
    for t in list(attr_node.findall("f:Save/f:Field", NS)) + list(attr_node.findall("f:UseAlways/f:Field", NS)):
        r = rename_path_text(_text(t), old, new)
        if r is not None:
            t.text = r
            hit(local_name(t.getparent()))
    for g in attr_node.findall("f:Columns/f:AdditionalColumns", NS):
        r = rename_path_text(g.get('table') or '', old, new)
        if r is not None:
            g.set('table', r)
            hit('AdditionalColumns')
    if not cnt:
        return 'ссылок в форме нет'
    return 'перепривязано: ' + ', '.join(f"{k} ×{v}" for k, v in cnt.items())


# Заголовок, выведенный из имени (только ru, совпадает с выводом из старого имени), — следует за именем,
# как в Конфигураторе; свой заголовок остаётся
def update_auto_title(node, old, new, label):
    t = node.find("f:Title", NS)
    if t is None:
        return
    items = t.findall("v8:item", NS)
    if len(items) != 1:
        return
    lang = items[0].find("v8:lang", NS)
    content = items[0].find("v8:content", NS)
    if lang is None or (lang.text or '').lower() != 'ru' or content is None:
        return
    if (content.text or '') != title_from_name(old):
        return
    nt = title_from_name(new)
    change_log.append(f"  ~ {label}: title \"{content.text or ''}\" → \"{nt}\"")
    content.text = nt


# Общее у rename: ключи, новое имя, флаг модуля
def get_rename_args(op, section, idx):
    c = f"{section}[{idx}] rename '{op.get('rename')}'"
    assert_op_keys(op, ['rename', 'to', 'renameInModule'], c)
    new = '' if op.get('to') is None else str(op.get('to'))
    if not new:
        fail(f"{c}: укажи новое имя — to")
    if not re.match(r'^[^\W\d]\w*$', new):
        fail(f"{c}: '{new}' — не имя: буквы, цифры и _, первая не цифра")
    in_module = False
    if 'renameInModule' in op:
        in_module = to_dsl_bool(op.get('renameInModule'), f"{c}: renameInModule", False)
    return {'C': c, 'Old': str(op.get('rename')), 'New': new, 'InModule': in_module}


def invoke_attr_rename(op, idx):
    global section_changed
    a = get_rename_args(op, 'attributes', idx)
    c = a['C']
    new = a['New']
    if '.' in a['Old']:
        r = resolve_column_path(a['Old'], c)
        if r['Column'] is None:
            fail(f"{c}: колонка не найдена")
        attr_name = r['Attr'].get('name')
        if test_borrowed(attr_name, 'attribute'):
            fail(f"{c}: колонка заимствованного реквизита — имя задаёт исходная форма")
        old = r['Column'].get('name')
        for x in r['Container'].findall("f:Column", NS):
            if (x.get('name') or '').lower() == new.lower() and x is not r['Column']:
                fail(f"{c}: колонка '{new}' уже есть")
        base = r['Table'] if r['Table'] is not None else attr_name
        summary = rename_form_paths(f"{base}.{old}", f"{base}.{new}", r['Attr'])
        r['Column'].set('name', new)
        change_log.append(f"  ~ {base}.{old} → {base}.{new}: {summary}")
        update_auto_title(r['Column'], old, new, f"{base}.{new}")
        section_changed += 1
        # Колонку в коде достают через строку таблицы — к какой таблице относится строка, не понять
        add_module_candidates(f"column '{base}.{old}' renamed to '{new}' — columns are referenced through table rows, so code is not rewritten; check these lines:", rf"\.\s*{re.escape(old)}(?![\wА-Яа-яЁё])")
        return
    node = find_section_item('Attributes', 'Attribute', a['Old'])
    if node is None:
        fail(f"{c}: реквизит не найден в форме")
    old = node.get('name')
    if test_borrowed(old, 'attribute'):
        fail(f"{c}: заимствованный реквизит — имя задаёт исходная форма")
    if test_main_attribute(node):
        fail(f"{c}: основной реквизит не переименовывается — от его имени идут пути всей формы")
    other = find_section_item('Attributes', 'Attribute', new)
    if other is not None and other is not node:
        fail(f"{c}: реквизит '{new}' уже есть в форме")
    summary = rename_form_paths(old, new, node)
    node.set('name', new)
    change_log.append(f"  ~ {old} → {new}: {summary}")
    update_auto_title(node, old, new, new)
    section_changed += 1
    rename_in_module(old, new, 'attribute', a['InModule'])


def invoke_cmd_rename(op, idx):
    global section_changed
    a = get_rename_args(op, 'commands', idx)
    c = a['C']
    new = a['New']
    node = find_section_item('Commands', 'Command', a['Old'])
    if node is None:
        fail(f"{c}: команда не найдена в форме")
    old = node.get('name')
    if test_borrowed(old, 'command'):
        fail(f"{c}: заимствованная команда — имя задаёт исходная форма")
    other = find_section_item('Commands', 'Command', new)
    if other is not None and other is not node:
        fail(f"{c}: команда '{new}' уже есть в форме")
    n = 0
    refs = []
    for s in get_element_scopes():
        refs.extend(s.iterfind(".//f:CommandName", NS))
    refs.extend(root.findall("f:CommandInterface//f:Item/f:Command", NS))
    for t in refs:
        if _text(t).lower() == f"form.command.{old}".lower():
            t.text = f"Form.Command.{new}"
            n += 1
    node.set('name', new)
    change_log.append(f"  ~ команда {old} → {new}: {'перепривязано кнопок и пунктов интерфейса: ' + str(n) if n > 0 else 'ссылок в форме нет'}")
    update_auto_title(node, old, new, f"команда {new}")
    section_changed += 1
    rename_in_module(old, new, 'command', a['InModule'])


def invoke_param_rename(op, idx):
    global section_changed
    a = get_rename_args(op, 'parameters', idx)
    c = a['C']
    new = a['New']
    node = find_section_item('Parameters', 'Parameter', a['Old'])
    if node is None:
        fail(f"{c}: параметр не найден в форме")
    old = node.get('name')
    if test_borrowed(old, 'parameter'):
        fail(f"{c}: заимствованный параметр — имя задаёт исходная форма")
    other = find_section_item('Parameters', 'Parameter', new)
    if other is not None and other is not node:
        fail(f"{c}: параметр '{new}' уже есть в форме")
    node.set('name', new)
    change_log.append(f"  ~ параметр {old} → {new}")
    section_changed += 1
    rename_in_module(old, new, 'parameter', a['InModule'])


# ── 10. Elements: добавление, перенос, изменение, удаление — по порядку ──

companion_count = 0

elements_list = defn.get("elements") or []
if not isinstance(elements_list, list):
    elements_list = [elements_list]
if elements_list:
    ops = elements_list

    # Вид каждой операции: ключ типа — добавление, move/set — над существующим элементом.
    op_kinds = []
    for i, op in enumerate(ops):
        kinds = []
        if isinstance(op, dict):
            for k in ('move', 'set', 'remove'):
                if k in op:
                    kinds.append(k)
            # Тип элемента XML-именем или по-русски (InputField, ПолеВвода) → канонический ключ
            if not kinds:
                normalize_element_type_synonyms(op)
            # У set ключ типа — свойство (group — ориентация); остальные ключи типа set отвергнет сам.
            if 'set' not in kinds:
                if 'autoCmdBar' in op:
                    kinds.append('autoCmdBar')
                else:
                    for k in ELEMENT_KEYS:
                        if k in op:
                            kinds.append(k)
                            break
        if not kinds:
            fail(f"elements[{i}]: не понять действие — нужен тип элемента (input, group, …), move, set или remove")
        if len(kinds) > 1:
            fail(f"elements[{i}]: одна запись — одно действие, а здесь {' и '.join(kinds)}")
        op_kinds.append(kinds[0])

    # Имена добавляемых элементов уникальны (требование 1С): внутри JSON (рекурсивно по
    # children/columns) и против уже существующих элементов формы.
    def _walk_elem_names(el, seen):
        tk = None
        for key in ELEMENT_KEYS:
            if key in el and el[key] is not None:
                tk = key
                break
        if tk:
            _assert_edit_unique(get_element_name(el, tk), seen, "element name")
        for c in el.get("children", []) or []:
            _walk_elem_names(c, seen)
        for c in el.get("columns", []) or []:
            _walk_elem_names(c, seen)

    dsl_elem_names = set()
    for i, op in enumerate(ops):
        if op_kinds[i] in ('move', 'set', 'remove', 'autoCmdBar'):
            continue
        _walk_elem_names(op, dsl_elem_names)

    start_elem_id = next_elem_id
    for i, op in enumerate(ops):
        if op_kinds[i] == 'move':
            invoke_move(op, i)
        elif op_kinds[i] == 'set':
            invoke_set(op, i)
        elif op_kinds[i] == 'remove':
            invoke_remove(op, i)
        elif op_kinds[i] == 'autoCmdBar':
            invoke_auto_cmd_bar(op, i)
        else:
            invoke_add(op, op_kinds[i], i)
    companion_count = (next_elem_id - start_elem_id) - added_count

# ── 11. Attributes: удаление, изменение, колонки по пути, добавление — по порядку ──

added_attrs = []

_attr_ops = defn.get("attributes") or []
if not isinstance(_attr_ops, list):
    _attr_ops = [_attr_ops]
for _i, _op in enumerate(_attr_ops):
    if isinstance(_op, dict) and "remove" in _op:
        assert_op_keys(_op, ['remove'], f"attributes[{_i}] remove")
        for _rn in _names_of(_op.get("remove")):
            if '.' in _rn:
                remove_attr_column(_rn, _i)
            else:
                remove_form_attribute({"remove": _rn}, _i)
    elif isinstance(_op, dict) and "set" in _op:
        invoke_attr_set(_op, _i)
    elif isinstance(_op, dict) and "rename" in _op:
        invoke_attr_rename(_op, _i)
    elif '.' in str(_op.get("name")):
        add_attr_column(_op, _i)
    else:
        add_form_attribute(_op, _i)

# ── 12. Commands: удаление, изменение, добавление — по порядку ──

added_cmds = []

_cmd_ops = defn.get("commands") or []
if not isinstance(_cmd_ops, list):
    _cmd_ops = [_cmd_ops]
for _i, _op in enumerate(_cmd_ops):
    if isinstance(_op, dict) and "remove" in _op:
        assert_op_keys(_op, ['remove'], f"commands[{_i}] remove")
        for _rn in _names_of(_op.get("remove")):
            remove_form_command({"remove": _rn}, _i)
        continue
    if isinstance(_op, dict) and "set" in _op:
        invoke_cmd_set(_op, _i)
        continue
    if isinstance(_op, dict) and "rename" in _op:
        invoke_cmd_rename(_op, _i)
        continue
    assert_op_keys(_op, CMD_KEYS, f"commands[{_i}] '{_op.get('name')}'")
    cmds_section = get_or_create_root_section('Commands')
    for c in cmds_section.findall("f:Command", NS):
        if (c.get('name') or '').lower() == str(_op['name']).lower():
            print(f"[ERROR] Command '{_op['name']}' already exists in form — command names must be unique; to change it: {{ \"set\": \"{_op['name']}\", … }}")
            sys.exit(1)
    # Команды пишет эмиттер form-compile (все его ключи); id — из пула формы
    wrap = invoke_section_emit(lambda lines: emit_commands(lines, [_op], '\t'), normalize=True)[0]
    for node in list(wrap.findall("f:Command", NS)):
        cmd_id = new_cmd_id()
        node.set('id', str(cmd_id))
        wrap.remove(node)
        node.tail = None
        insert_into_container(cmds_section, node, None, get_child_indent(cmds_section))
        acts = node.findall("f:Action", NS)
        if len(acts) == 1:
            action_str = f" -> {acts[0].text or ''}"
        elif len(acts) > 1:
            action_str = f" -> {len(acts)} action(s)"
        else:
            action_str = ""
        added_cmds.append(f"  + {node.get('name')}{action_str} (id={cmd_id})")

# ── 12b. Add form-level events ──────────────────────────────

added_form_events = []

form_events_list = defn.get("formEvents") or []
if form_events_list:
    events_section = root.find("f:Events", NS)
    if events_section is None:
        events_section = etree.Element(f"{{{FORM_NS}}}Events")
        # Insert after AutoCommandBar (Events come after AutoCommandBar in 1C)
        acb_node = root.find("f:AutoCommandBar", NS)
        if acb_node is not None:
            acb_idx = list(root).index(acb_node)
            acb_node.tail = (acb_node.tail or "") + "\r\n\t"
            root.insert(acb_idx + 1, events_section)
        else:
            root.append(events_section)

    evt_child_indent = get_child_indent(events_section)
    if not evt_child_indent:
        evt_child_indent = "\t\t"

    xml_lines.clear()
    X(f"<_F {ALL_NS_DECL}>")
    for fe in form_events_list:
        fe_name = str(fe["name"])
        fe_handler = str(fe["handler"])
        call_type_attr = f' callType="{fe["callType"]}"' if fe.get("callType") else ""
        X(f'{evt_child_indent}<Event name="{fe_name}"{call_type_attr}>{fe_handler}</Event>')
        ct_str = f"[{fe['callType']}]" if fe.get("callType") else ""
        added_form_events.append(f"  + {fe_name}{ct_str} -> {fe_handler}")
        register_handler(fe_handler, 'form', 'Form', fe_name)
    X("</_F>")

    frag_text = "\n".join(xml_lines)
    frag_root = parse_fragment(frag_text)
    imported_events = import_element_nodes(frag_root)

    for node in imported_events:
        insert_into_container(events_section, node, None, evt_child_indent)

# ── 12c. Add element-level events ───────────────────────────

added_elem_events = []

elem_events_list = defn.get("elementEvents") or []
if elem_events_list:
    if root_ci is None:
        root_ci = root.find("f:ChildItems", NS)

    for ee in elem_events_list:
        target_name = str(ee["element"])
        target_el = find_element(root_ci, target_name)
        if target_el is None:
            print(f"[WARN] Element '{target_name}' not found -- skipping elementEvent")
            continue

        # Find or create Events element within the target
        target_events = target_el.find("f:Events", NS)
        if target_events is None:
            target_events = etree.SubElement(target_el, f"{{{FORM_NS}}}Events")

        ee_child_indent = get_child_indent(target_events)
        if not ee_child_indent:
            parent_indent = get_child_indent(target_el)
            ee_child_indent = parent_indent + "\t"

        ee_name = str(ee["name"])
        ee_handler = str(ee["handler"])
        call_type_attr = f' callType="{ee["callType"]}"' if ee.get("callType") else ""

        xml_lines.clear()
        X(f"<_F {ALL_NS_DECL}>")
        X(f'{ee_child_indent}<Event name="{ee_name}"{call_type_attr}>{ee_handler}</Event>')
        X("</_F>")

        frag_text = "\n".join(xml_lines)
        frag_root = parse_fragment(frag_text)
        imported_ee = import_element_nodes(frag_root)

        for node in imported_ee:
            insert_into_container(target_events, node, None, ee_child_indent)

        ct_str = f"[{ee['callType']}]" if ee.get("callType") else ""
        added_elem_events.append(f"  + {target_name}.{ee_name}{ct_str} -> {ee_handler}")
        tbl = get_nearest_table(target_el, True)
        register_handler(ee_handler, 'element', local_name(target_el), ee_name, tbl.get('name') if tbl is not None else '')

# ── 12d. Форма: заголовок, свойства, события, исключённые команды, параметры, оформление, интерфейс ──

form_log = []
form_changed = 0

# Заголовок формы. Новый заголовок без AutoTitle в форме — AutoTitle=false (как в form-compile:
# иначе платформа допишет к нему синоним объекта).
_props = defn.get('properties')
_form_title_val, _has_form_title = None, False
_props_title = isinstance(_props, dict) and 'title' in _props
if 'title' in defn:
    if _props_title:
        fail("заголовок формы задан дважды — в title и в properties.title")
    _form_title_val, _has_form_title = defn.get('title'), True
elif _props_title:
    _form_title_val, _has_form_title = _props.get('title'), True
_auto_given = isinstance(_props, dict) and 'autoTitle' in _props
if _has_form_title:
    _t_node = root.find("f:Title", NS)
    if _form_title_val is None or (isinstance(_form_title_val, str) and _form_title_val == ''):
        if _t_node is not None:
            remove_node_with_ws(_t_node)
            form_log.append("  * заголовок убран")
            form_changed += 1
        # Без своего заголовка форма берёт синоним объекта — AutoTitle=false оставил бы её без заголовка
        _at = root.find("f:AutoTitle", NS)
        if not _auto_given and _at is not None and (_at.text or '').strip() == 'false':
            set_form_property('autoTitle', None)
    else:
        if _t_node is None:
            insert_root_child(etree.Element(f"{{{FORM_NS}}}Title"))
        set_ml_tag(root, 'Title', _form_title_val)
        _shown = _form_title_val if isinstance(_form_title_val, str) else " ".join(f"{k}:{v}" for k, v in _form_title_val.items())
        form_log.append(f"  * заголовок \"{_shown}\"")
        form_changed += 1
        if not _auto_given and root.find("f:AutoTitle", NS) is None:
            set_form_property('autoTitle', False)

if _props:
    if not isinstance(_props, dict):
        fail("properties — объект { свойство: значение }")
    for _k, _v in _props.items():
        if _k.lower() == 'title':
            continue
        set_form_property(_k, _v)

if 'events' in defn:
    add_form_events_dsl(defn.get('events'))

if 'excludedCommands' in defn:
    update_excluded_commands(defn.get('excludedCommands'))

if 'parameters' in defn:
    update_form_parameters(defn.get('parameters'))

if 'conditionalAppearance' in defn:
    add_form_conditional_appearance(defn.get('conditionalAppearance'))

if 'commandInterface' in defn:
    add_form_command_interface(defn.get('commandInterface'))

# В форме расширения обработчик без callType платформа читает как Before и так и пишет (замер на стенде) —
# новым обработчикам вне BaseForm ставим его сразу, чтобы выгрузка не переписывала файл
if is_extension:
    for _n in list(root.iter(f"{{{FORM_NS}}}Event", f"{{{FORM_NS}}}Action")):
        if _n in _preexisting_handlers or _n.get('callType') is not None:
            continue
        if any(local_name(a) == 'BaseForm' for a in _n.iterancestors()):
            continue
        _n.set('callType', 'Before')

# Вид вызова обработчика (callType) бывает только в форме расширения
if not is_extension:
    _ct_node = next((n for n in root.iter() if isinstance(n.tag, str) and n.get('callType') is not None), None)
    if _ct_node is not None:
        fail(f"callType '{_ct_node.get('callType')}' у '{_ct_node.text or ''}' — вид вызова обработчика задаётся только в форме расширения")

# ── 13. Save ────────────────────────────────────────────────

report_unknown_events()

# Round-trip: определить стиль исходного файла (на диске он ещё не перезаписан).
try:
    _fe_raw = open(resolved_form_path, "rb").read()
except OSError:
    _fe_raw = None
if _fe_raw is not None:
    _fe_bom = _fe_raw.startswith(b"\xef\xbb\xbf")
    _fe_body = _fe_raw[3:] if _fe_bom else _fe_raw
    _fe_crlf = b"\r\n" in _fe_body
    _fe_enc_m = re.search(rb'encoding="([^"]+)"', _fe_body[:200])
    _fe_enc = _fe_enc_m.group(1).decode("ascii") if _fe_enc_m else "utf-8"
    _fe_final_nl = _fe_body.endswith(b"\n")
else:
    _fe_bom, _fe_crlf, _fe_enc, _fe_final_nl = True, False, "utf-8", True

xml_bytes = etree.tostring(tree, xml_declaration=True, encoding="UTF-8")
# Добавленные dcssch:-узлы в форме, где корень dcssch не объявляет (режим совместимости ниже 8.3.19),
# сериализатор снабжает локальным xmlns:dcssch. Платформа объявляет его только в корне — переносим туда,
# на место по алфавиту (перед dcsset). Зеркало блока в ps1.
_dcssch_decl = b' xmlns:dcssch="http://v8.1c.ru/8.1/data-composition-system/schema"'
_root_start = xml_bytes.find(b'<Form ')
_root_end = xml_bytes.find(b'>', _root_start) if _root_start >= 0 else -1
if _root_end >= 0 and xml_bytes.find(_dcssch_decl, _root_end) >= 0:
    _head = xml_bytes[:_root_end]
    if _dcssch_decl not in _head:
        _head = (_head.replace(b' xmlns:dcsset=', _dcssch_decl + b' xmlns:dcsset=', 1)
                 if b' xmlns:dcsset=' in _head else _head + _dcssch_decl)
    xml_bytes = _head + xml_bytes[_root_end:].replace(_dcssch_decl, b'')
# Восстановить регистр encoding как в оригинале.
xml_bytes = xml_bytes.replace(
    b"<?xml version='1.0' encoding='UTF-8'?>",
    b'<?xml version="1.0" encoding="' + _fe_enc.encode("ascii") + b'"?>')
# Канонизировать переносы к LF (убирает &#13; от \r в tail'ах).
xml_bytes = (xml_bytes.replace(b"&#13;\n", b"\n").replace(b"&#13;", b"")
             .replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
# Финальный перенос — как в оригинале.
xml_bytes = xml_bytes.rstrip(b"\n")
if _fe_final_nl:
    xml_bytes += b"\n"
# EOL — как в оригинале.
if _fe_crlf:
    xml_bytes = xml_bytes.replace(b"\n", b"\r\n")
# Write preserving BOM as in original.
with open(resolved_form_path, "wb") as f:
    if _fe_bom:
        f.write(b'\xef\xbb\xbf')
    f.write(xml_bytes)
save_module_edits()
handler_report = update_form_module(resolved_form_path, form_path)

# ── 14. Summary ─────────────────────────────────────────────

if is_extension:
    print("[EXTENSION] BaseForm detected — IDs start at 1000000+")
    print()

if added_form_events:
    print("Added form events:")
    for line in added_form_events:
        print(line)
    print()

if added_elem_events:
    print("Added element events:")
    for line in added_elem_events:
        print(line)
    print()

if op_log:
    print("Elements:")
    for line in op_log:
        print(line)
    print()

if remove_log:
    print("Removed:")
    for line in remove_log:
        print(line)
    print()

resolve_unbound_handlers()
if left_handlers:
    print("Handlers left in module (delete if unused):")
    for h in left_handlers:
        print(f"  {h}")
    print()

if form_log:
    print("Form:")
    for line in form_log:
        print(line)
    print()

if change_log:
    print("Changed attributes, commands, parameters:")
    for line in change_log:
        print(line)
    print()

if added_attrs:
    print("Added attributes:")
    for line in added_attrs:
        print(line)
    print()

if added_cmds:
    print("Added commands:")
    for line in added_cmds:
        print(line)
    print()

if handler_report:
    for line in handler_report:
        print(line)
    print()

if module_log:
    print("Module.bsl — references renamed (code outside the form module is not checked):")
    for line in module_log:
        print(line)
    print()

# Предупреждения — последним блоком: их должно быть видно
if warn_log:
    for line in warn_log:
        print(line)
    print()

print("---")
total_parts = []
if added_form_events:
    total_parts.append(f"{len(added_form_events)} form event(s)")
if added_elem_events:
    total_parts.append(f"{len(added_elem_events)} element event(s)")
if added_count > 0:
    comp_str = f" (+{companion_count} companions)" if companion_count > 0 else ""
    total_parts.append(f"{added_count} element(s){comp_str}")
if moved_count > 0:
    total_parts.append(f"{moved_count} moved")
if changed_count > 0:
    total_parts.append(f"{changed_count} property change(s)")
if removed_count > 0:
    total_parts.append(f"{removed_count} removed")
if section_changed > 0:
    total_parts.append(f"{section_changed} attribute/command/parameter change(s)")
if added_attrs:
    total_parts.append(f"{len(added_attrs)} attribute(s)")
if added_cmds:
    total_parts.append(f"{len(added_cmds)} command(s)")
if form_changed > 0:
    total_parts.append(f"{form_changed} form change(s)")
if not total_parts:
    total_parts.append("no changes")
print(f"Total: {', '.join(total_parts)}")
print("Run /form-validate to verify.")
