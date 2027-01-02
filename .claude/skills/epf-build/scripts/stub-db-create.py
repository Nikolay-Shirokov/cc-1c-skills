#!/usr/bin/env python3
# stub-db-create v1.24 — Create temp 1C infobase with metadata stubs for EPF/ERF build
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import hashlib
import io
import json
import os
import shutil
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid


IBCMD_NOUSER_HINT = (
    "[ibcmd] No -UserName/-Password given; the infobase may require authentication. "
    "On Windows ibcmd reads credentials from the console (stdin is ignored), so this "
    "call may block instead of failing. If it does not return promptly, abort and "
    "re-run with -UserName and -Password.\n"
)


def run_platform_process(cmd):
    """Run the platform with stdin closed (EOF) and capture its output.

    Waits for the process, not for EOF on its pipes: a process the platform leaves behind
    (crashpad_handler on 8.5) inherits them and keeps them open. By the time the platform
    exits, what it wrote is already buffered; the reader threads get a second to drain it."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdin.close()
    chunks = {p.stdout: [], p.stderr: []}

    def drain(stream):
        # Chunked reads: read() returns only at EOF, and a held pipe never gives one
        while True:
            data = os.read(stream.fileno(), 65536)
            if not data:
                break
            chunks[stream].append(data)

    readers = [threading.Thread(target=drain, args=(s,), daemon=True) for s in (p.stdout, p.stderr)]
    for t in readers:
        t.start()
    try:
        while True:
            try:
                returncode = p.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass   # short waits: on Windows an endless one doesn't see Ctrl+C until the child exits
    except BaseException:
        # Like subprocess.run: an interrupt must not leave the platform running, holding the
        # infobase lock and the license
        p.kill()
        p.wait()
        raise
    deadline = time.monotonic() + 1
    for t in readers:
        t.join(max(0, deadline - time.monotonic()))
    result = subprocess.CompletedProcess(cmd, returncode, b"".join(chunks[p.stdout]), b"".join(chunks[p.stderr]))
    # A pipe still held by a leftover process stays with its blocked reader
    for t, stream in zip(readers, (p.stdout, p.stderr)):
        if not t.is_alive():
            stream.close()
    return result


def decode_platform_bytes(data):
    """ibcmd writes UTF-8 (checked on 8.3.24, 8.3.27, 8.5), a crashing 1cv8 may still emit
    OEM text. Decode strictly as UTF-8 and fall back to cp866 on invalid bytes — the locale
    code page (what text=True uses) mangles both."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp866", errors="replace")


def clean_path(value, param=""):
    """Forgive what is unambiguous in a path the caller passed: surrounding whitespace,
    surrounding quotes that survived shell parsing, a trailing separator. A quote left
    inside afterwards cannot be part of a real path — reject it by name instead of letting
    1C answer with its opaque "Неверные или отсутствующие параметры соединения"."""
    if not value:
        return value
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    # «C:x» — от текущего каталога диска C, своего у каждого процесса: смысл не угадать, почти
    # всегда это опечатка в «C:\x». Отказ с подсказкой, а не путь «где-то» у платформы.
    if os.name == "nt" and re.match(r"^[A-Za-z]:(?![\\/])", v):
        drive = v[:2]
        print(f"Error: {param or 'path'} is relative to the current directory of drive {drive} ({value})"
              f" - use {drive}\\{v[2:]} or a path without a drive")
        sys.exit(1)
    if len(v) > 3 and v[-1] in "\\/":
        v = v[:-1]
    if '"' in v:
        print(f"Error: {param or 'path'} contains a quote character: {value}")
        sys.exit(1)
    return v


def quote_if_needed(token):
    """Extra arguments come from the caller unquoted; the 1cv8 command line is joined
    verbatim, so a token with a space needs quotes of its own."""
    if token and (" " in token or "\t" in token) and '"' not in token:
        return f'"{token}"'
    return token


def run_v8(v8path, arguments):
    """Run 1cv8 in batch mode and capture its console output.

    The arguments carry their own quotes inside the value (File="C:\\a b") — that is where
    1C's parser expects them, on Windows and on *nix alike. Windows list2cmdline would
    escape those quotes, so there the command line is handed over ready-made.

    На POSIX аргументы уходят СПИСКОМ, и кавычки, нужные для склейки на Windows, стали бы
    частью значения: путь с пробелом платформа не находит («Неопределена информационная
    база»), многословный -comment теряет молча. Поэтому здесь снимается ОДИН слой
    обрамляющих кавычек. Склеенные ключи (/N"user", /ConfigurationRepositoryF"путь",
    File="…") не задеты: у них кавычки внутри токена, а не по краям.
    """
    if os.name == "nt":
        cmd = '"' + v8path + '" ' + " ".join(arguments)
    else:
        def strip_framing_quotes(a):
            # Кавычки, которыми мы обрамляем значения ради склейки на Windows, на POSIX
            # становятся ЧАСТЬЮ значения. Проверено на darwin: путь с пробелом отдельным
            # токеном даёт «Неопределена информационная база», а склеенный
            # /ConfigurationRepositoryF"путь с пробелом" — «завершилось с ошибкой»;
            # без кавычек обе формы работают.
            if len(a) > 1 and a[0] == '"' and a[-1] == '"':
                return a[1:-1]                       # "значение" отдельным токеном
            if a[0:1] == "/" and a[-1:] == '"' and '"' in a[:-1]:
                i = a.index('"')
                return a[:i] + a[i + 1:-1]           # /N"имя" -> /Nимя
            return a                                 # File="…" не трогаем: там кавычки —
                                                     # часть синтаксиса строки соединения,
                                                     # и с ними на POSIX всё работает
        cmd = [v8path] + [strip_framing_quotes(a) for a in arguments]
    r = run_platform_process(cmd)
    r.stdout = decode_platform_bytes(r.stdout)
    r.stderr = decode_platform_bytes(r.stderr)
    return r


def print_platform_output(result):
    """Print what the platform wrote to the console as its own labelled block. Silence stays
    silent: in batch mode 1cv8 reports through /Out and prints nothing here."""
    text = ((result.stdout or "") + (result.stderr or "")).rstrip()
    if not text:
        return
    limit = 65536
    if len(text) > limit:
        text = f"[... обрезано, показаны последние {limit} символов ...]\n" + text[-limit:]
    print("--- Вывод платформы ---")
    print(text)
    print("--- End ---")


def run_ibcmd(cmd, has_username=False, warn_no_user=True):
    """Run an ibcmd command non-interactively.

    The closed stdin (EOF) makes ibcmd's auth prompt fast-fail instead of hanging.
    On Windows without -UserName ibcmd reads the console directly and may still block —
    that residual case is flagged via IBCMD_NOUSER_HINT (model-facing).
    """
    if warn_no_user and os.name == "nt" and not has_username:
        sys.stdout.write(IBCMD_NOUSER_HINT)
        sys.stderr.flush()
    r = run_platform_process(cmd)
    r.stdout = decode_platform_bytes(r.stdout)
    r.stderr = decode_platform_bytes(r.stderr)
    return r


# --- Additional platform arguments ---
V8_OWNED_KEYS = [
    "DESIGNER", "ENTERPRISE", "CREATEINFOBASE", "CONFIG",
    "/F", "/S", "/N", "/P", "/Out", "/DisableStartupDialogs",
    "/UseTemplate", "/AddToList", "/Execute", "/C", "/URL", "/UC",
    "/DumpIB", "/RestoreIB", "/DumpCfg", "/LoadCfg",
    "/DumpConfigToFiles", "/LoadConfigFromFiles", "/UpdateDBCfg",
    "/DumpExternalDataProcessorOrReportToFiles", "/LoadExternalDataProcessorOrReportFromFiles",
]
# Пакетные команды платформы. В одной командной строке DESIGNER выполняет ТОЛЬКО ПОСЛЕДНЮЮ,
# остальные молча отбрасывает (проверено на 8.3.24: /LoadConfigFromFiles вместе с
# /CheckCanApplyConfigurationExtensions завершились кодом 0 с пустым логом, и загрузка НЕ
# состоялась). Такая команда в дополнительных аргументах подменяет собой операцию навыка, а навык
# отчитывается успехом. Дополнительные аргументы — это опции, а не режимы.
V8_BATCH_KEYS = [
    "/CheckConfig", "/CheckModules", "/CheckCanApplyConfigurationExtensions",
    "/DumpDBCfgList", "/DeleteCfg", "/UpdateCfg", "/CompareCfg", "/MergeCfg",
    "/ManageCfgSupport", "/RollbackCfg", "/ConvertFiles",
]

IBCMD_OWNED_KEYS = [
    "--db-path", "--data", "--out", "--file", "--load", "--restore",
    "--import", "--export", "--apply", "--force", "--create-database",
    "--user", "--password",
]
V8_SECRET_KEYS = ["/P", "/UC", "/WSP", "/AWSP", "/N"]
IBCMD_SECRET_KEYS = ["--password", "--token", "--db-pwd", "--user"]


def arg_key_match(token, key):
    """Token matches a key when it equals it, or starts with it and the next character
    is not a letter — catches glued /N"user" and --password=x, while keeping
    /ClearCache distinct from /C."""
    if len(token) < len(key):
        return False
    if token[: len(key)].lower() != key.lower():
        return False
    if len(token) == len(key):
        return True
    return not token[len(key)].isalpha()


def project_extra_args(name):
    """v8args / ibcmdargs from .v8-project.json — same upward walk as v8path."""
    d = os.getcwd()
    while True:
        pf = os.path.join(d, ".v8-project.json")
        if os.path.isfile(pf):
            try:
                with open(pf, encoding="utf-8-sig") as f:
                    data = json.load(f)
                v = data.get(name)
                if v:
                    # Строка вместо массива — один аргумент, как у PS (@($x)), а не список символов
                    if not isinstance(v, list):
                        v = [v]
                    return [str(x) for x in v]
            except Exception:
                pass
            return []
        parent = os.path.dirname(d)
        if parent == d:
            return []
        d = parent


def assert_extra_args(extra, engine, hints):
    """The platform accepts only one batch operation, and a duplicate connection or
    output key fails with an opaque 1C error — reject what the skill owns itself."""
    param = "-AdditionalIbcmdArguments" if engine == "ibcmd" else "-AdditionalV8Arguments"
    owned = IBCMD_OWNED_KEYS if engine == "ibcmd" else V8_OWNED_KEYS
    for tok in extra:
        if engine == "ibcmd" and not tok.startswith("-"):
            print(
                f"Error: '{tok}' is a positional token — pass values as --key=value "
                f"({param} cannot extend the ibcmd command)",
            )
            sys.exit(1)
        if engine != "ibcmd":
            for b in V8_BATCH_KEYS:
                if arg_key_match(tok, b):
                    print(
                        f"Error: {b} is a batch command; passed via {param} it would replace "
                        f"the skill's own operation (a command line runs only its last batch command)",
                    )
                    sys.exit(1)
        for k in owned:
            if arg_key_match(tok, k):
                hint = f" (use {hints[k]})" if hints and k in hints else ""
                print(
                    f"Error: {k} is controlled by the skill and cannot be passed via {param}{hint}",
                )
                sys.exit(1)


def format_args_for_display(arglist, engine):
    """Redact values of secret-prone keys in glued, =-joined and separate forms.
    Matching here is a plain prefix (no letter rule): over-masking costs nothing,
    a leaked password does."""
    keys = IBCMD_SECRET_KEYS if engine == "ibcmd" else V8_SECRET_KEYS
    res = []
    mask_next = False
    for tok in arglist:
        if mask_next:
            res.append("***")
            mask_next = False
            continue
        hit = None
        for k in keys:
            if tok[: len(k)].lower() == k.lower():
                hit = k
                break
        if hit is None:
            res.append(tok)
        elif len(tok) == len(hit):
            res.append(tok)
            mask_next = True
        elif tok[len(hit)] == "=":
            res.append(hit + "=***")
        else:
            res.append(hit + "***")
    return res


def extract_extra_args(argv, known_opts):
    """argparse refuses values that start with '-' (every ibcmd key does), so pull the two
    escape-hatch lists out of argv by hand: after the flag, take everything up to the next
    declared skill option. Returns (remaining_argv, v8_extra, ibcmd_extra)."""
    rest, v8, ibcmd = [], [], []
    i = 0
    while i < len(argv):
        low = argv[i].lower()
        if low in ("-additionalv8arguments", "-additionalibcmdarguments"):
            target = v8 if low == "-additionalv8arguments" else ibcmd
            i += 1
            while i < len(argv) and argv[i].lower() not in known_opts:
                target.append(argv[i])
                i += 1
            continue
        rest.append(argv[i])
        i += 1
    return rest, v8, ibcmd


def resolve_extra_args(engine, v8_extra, ibcmd_extra, hints):
    """Pick the argument list for the selected engine and validate it. An explicitly
    passed parameter for the other engine is an error; the same keys coming from
    .v8-project.json simply do not apply — a project may describe both engines.

    Comma-separated elements are split apart: PowerShell's -File cannot bind an array,
    so that form is the documented one and both ports must accept it. A value containing
    a comma is not supported."""
    v8_extra = [p for tok in v8_extra for p in str(tok).split(",") if p]
    ibcmd_extra = [p for tok in ibcmd_extra for p in str(tok).split(",") if p]
    if engine == "ibcmd" and v8_extra:
        print(
            "Error: -AdditionalV8Arguments applies to 1cv8 only; the selected engine is ibcmd "
            "(use -AdditionalIbcmdArguments)",
        )
        sys.exit(1)
    if engine != "ibcmd" and ibcmd_extra:
        print(
            "Error: -AdditionalIbcmdArguments applies to ibcmd only; the selected engine is 1cv8 "
            "(use -AdditionalV8Arguments)",
        )
        sys.exit(1)
    if engine == "ibcmd":
        extra = project_extra_args("ibcmdargs") + list(ibcmd_extra)
    else:
        extra = project_extra_args("v8args") + list(v8_extra)
    if extra:
        assert_extra_args(extra, engine, hints)
    return extra


def new_uuid():
    return str(uuid.uuid4())


def scan_ref_types(source_dir):
    """Scan XML files for reference/object/recordset types. Returns {metaType: {name: True}}."""
    type_map = {}

    ref_pattern = re.compile(
        r'(?:cfg:|d\dp1:)(CatalogRef|DocumentRef|EnumRef|ChartOfAccountsRef'
        r'|ChartOfCharacteristicTypesRef|ChartOfCalculationTypesRef'
        r'|ExchangePlanRef|BusinessProcessRef|TaskRef)'
        r'\.([A-Za-z\u0400-\u04FF\d_]+)'
    )
    obj_pattern = re.compile(
        r'(?:cfg:|d\dp1:)(CatalogObject|DocumentObject|ChartOfAccountsObject'
        r'|ChartOfCharacteristicTypesObject|ChartOfCalculationTypesObject'
        r'|ExchangePlanObject|BusinessProcessObject|TaskObject)'
        r'\.([A-Za-z\u0400-\u04FF\d_]+)'
    )
    rs_pattern = re.compile(
        r'(?:cfg:|d\dp1:)(InformationRegisterRecordSet|AccumulationRegisterRecordSet'
        r'|AccountingRegisterRecordSet|CalculationRegisterRecordSet)'
        r'\.([A-Za-z\u0400-\u04FF\d_]+)'
    )
    char_pattern = re.compile(r'cfg:Characteristic\.([A-Za-z\u0400-\u04FF\d_]+)')
    dt_pattern = re.compile(r'cfg:DefinedType\.([A-Za-z\u0400-\u04FF\d_]+)')

    ref_map = {
        'CatalogRef': 'Catalog', 'DocumentRef': 'Document', 'EnumRef': 'Enum',
        'ChartOfAccountsRef': 'ChartOfAccounts',
        'ChartOfCharacteristicTypesRef': 'ChartOfCharacteristicTypes',
        'ChartOfCalculationTypesRef': 'ChartOfCalculationTypes',
        'ExchangePlanRef': 'ExchangePlan', 'BusinessProcessRef': 'BusinessProcess', 'TaskRef': 'Task',
    }
    obj_map = {
        'CatalogObject': 'Catalog', 'DocumentObject': 'Document',
        'ChartOfAccountsObject': 'ChartOfAccounts',
        'ChartOfCharacteristicTypesObject': 'ChartOfCharacteristicTypes',
        'ChartOfCalculationTypesObject': 'ChartOfCalculationTypes',
        'ExchangePlanObject': 'ExchangePlan', 'BusinessProcessObject': 'BusinessProcess', 'TaskObject': 'Task',
    }
    rs_map = {
        'InformationRegisterRecordSet': 'InformationRegister',
        'AccumulationRegisterRecordSet': 'AccumulationRegister',
        'AccountingRegisterRecordSet': 'AccountingRegister',
        'CalculationRegisterRecordSet': 'CalculationRegister',
    }

    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if not fn.endswith('.xml'):
                continue
            fp = os.path.join(dirpath, fn)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as f:
                    content = f.read()
            except Exception:
                continue

            for m in ref_pattern.finditer(content):
                mt = ref_map[m.group(1)]
                type_map.setdefault(mt, {})[m.group(2)] = True
            for m in obj_pattern.finditer(content):
                mt = obj_map[m.group(1)]
                type_map.setdefault(mt, {})[m.group(2)] = True
            for m in rs_pattern.finditer(content):
                mt = rs_map[m.group(1)]
                type_map.setdefault(mt, {})[m.group(2)] = True
            for m in char_pattern.finditer(content):
                type_map.setdefault('ChartOfCharacteristicTypes', {})[m.group(1)] = True
            for m in dt_pattern.finditer(content):
                type_map.setdefault('DefinedType', {})[m.group(1)] = True

    return type_map


def format_rank(ver):
    """"2.20" → 220, "2.9" → 209. Строковое сравнение неверно ("2.9" > "2.17")."""
    m = re.match(r'^(\d+)\.(\d+)$', ver or '')
    return int(m.group(1)) * 100 + int(m.group(2)) if m else 0


def detect_stub_format_version(source_dir):
    """Версия формата заглушечной конфигурации.

    Заглушке нужна САМАЯ НИЗКАЯ работающая версия, а не версия исходников: ограничение платформы
    одностороннее — она читает формат не новее себя. Отсюда min(версия исходников, 2.17): на 2.17+
    заглушка остаётся 2.17 (как было), а под исходники 2.13-2.16 опускается до их версии, иначе
    конфигурация не загрузится платформой, которая эти исходники и выгрузила («Неизвестная версия
    формата 2.17 загружаемого файла», замерено на 8.3.20).

    Версию исходников берём из корня собираемого объекта (ExternalDataProcessor/ExternalReport);
    вложенные файлы — запасной вариант, если корень почему-то не попался.
    """
    root_version = ""
    any_version = ""
    ver_pattern = re.compile(r'<MetaDataObject[^>]+version="(\d+\.\d+)"')
    root_pattern = re.compile(r'<(ExternalDataProcessor|ExternalReport)[ >]')
    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if not fn.endswith('.xml'):
                continue
            try:
                with open(os.path.join(dirpath, fn), 'r', encoding='utf-8-sig') as f:
                    content = f.read()
            except Exception:
                continue
            m = ver_pattern.search(content)
            if not m:
                continue
            if not any_version:
                any_version = m.group(1)
            if not root_version and root_pattern.search(content):
                root_version = m.group(1)
    src_version = root_version or any_version or "2.17"
    src_rank = format_rank(src_version)
    return src_version if 0 < src_rank < format_rank("2.17") else "2.17"


# Режим совместимости заглушки — по той же логике, что и версия формата. Платформа отказывается
# работать с конфигурацией, чей режим выше её самой («Для работы с конфигурацией необходима версия
# платформы не меньше, чем 8.3.24»), и тогда объекты заглушки в базу не попадают: загрузка
# рапортует успех, а сборка падает на «Неизвестное имя типа». Ступени — лестница версий формата
# из docs/1c-configuration-spec.md.
COMPAT_BY_FORMAT = {
    "2.13": "Version8_3_20",
    "2.14": "Version8_3_21",
    "2.15": "Version8_3_22",
    "2.16": "Version8_3_23",
}


def stub_compatibility_mode(format_version):
    return COMPAT_BY_FORMAT.get(format_version, "Version8_3_24")


def scan_register_columns(source_dir):
    """Scan Form.xml for register record set columns referenced via DataPath.
    Returns {"RegisterType.RegisterName": {"col1": True, "col2": True}}."""
    import xml.etree.ElementTree as ET

    register_columns = {}
    std_cols = {'LineNumber', 'Period', 'Recorder', 'Active', 'RecordType'}
    rs_type_map = {
        'InformationRegisterRecordSet': 'InformationRegister',
        'AccumulationRegisterRecordSet': 'AccumulationRegister',
        'AccountingRegisterRecordSet': 'AccountingRegister',
        'CalculationRegisterRecordSet': 'CalculationRegister',
    }
    rs_pattern = re.compile(
        r'^(?:cfg:|d\dp1:)(InformationRegisterRecordSet|AccumulationRegisterRecordSet'
        r'|AccountingRegisterRecordSet|CalculationRegisterRecordSet)\.(.+)$'
    )
    dp_pattern = re.compile(r'<DataPath>([A-Za-z\u0400-\u04FF\d_]+)\.([A-Za-z\u0400-\u04FF\d_]+)</DataPath>')

    ns = {
        'v8': 'http://v8.1c.ru/8.1/data/core',
        'f': 'http://v8.1c.ru/8.3/xcf/logform',
    }

    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if fn != 'Form.xml':
                continue
            fp = os.path.join(dirpath, fn)
            try:
                with open(fp, 'r', encoding='utf-8-sig') as fh:
                    content = fh.read()
            except Exception:
                continue
            if '<Attributes>' not in content:
                continue

            # Parse form attributes to find register recordset types
            reg_attr_map = {}  # formAttrName -> "RegisterType.RegisterName"
            try:
                root = ET.fromstring(content)
                for attr_node in root.iter('{http://v8.1c.ru/8.3/xcf/logform}Attribute'):
                    attr_name = attr_node.get('name', '')
                    for type_node in attr_node.iter('{http://v8.1c.ru/8.1/data/core}Type'):
                        m = rs_pattern.match(type_node.text or '')
                        if m:
                            reg_type = rs_type_map[m.group(1)]
                            reg_key = f"{reg_type}.{m.group(2)}"
                            reg_attr_map[attr_name] = reg_key
                            register_columns.setdefault(reg_key, {})
            except Exception:
                continue

            # Find DataPath references like "AttrName.ColumnName"
            for m in dp_pattern.finditer(content):
                attr_name, col_name = m.group(1), m.group(2)
                if attr_name in reg_attr_map and col_name not in std_cols:
                    register_columns[reg_attr_map[attr_name]][col_name] = True

    return register_columns


STD_ATTR_RU = {
    'Ref': '\u0421\u0441\u044b\u043b\u043a\u0430', 'DeletionMark': '\u041f\u043e\u043c\u0435\u0442\u043a\u0430\u0423\u0434\u0430\u043b\u0435\u043d\u0438\u044f', 'Code': '\u041a\u043e\u0434', 'Description': '\u041d\u0430\u0438\u043c\u0435\u043d\u043e\u0432\u0430\u043d\u0438\u0435',
    'IsFolder': '\u042d\u0442\u043e\u0413\u0440\u0443\u043f\u043f\u0430', 'Predefined': '\u041f\u0440\u0435\u0434\u043e\u043f\u0440\u0435\u0434\u0435\u043b\u0435\u043d\u043d\u044b\u0439', 'PredefinedDataName': '\u0418\u043c\u044f\u041f\u0440\u0435\u0434\u043e\u043f\u0440\u0435\u0434\u0435\u043b\u0435\u043d\u043d\u044b\u0445\u0414\u0430\u043d\u043d\u044b\u0445',
    'Parent': '\u0420\u043e\u0434\u0438\u0442\u0435\u043b\u044c', 'Owner': '\u0412\u043b\u0430\u0434\u0435\u043b\u0435\u0446', 'Number': '\u041d\u043e\u043c\u0435\u0440', 'Date': '\u0414\u0430\u0442\u0430', 'Posted': '\u041f\u0440\u043e\u0432\u0435\u0434\u0435\u043d',
    'Order': '\u041f\u043e\u0440\u044f\u0434\u043e\u043a', 'Type': '\u0412\u0438\u0434', 'OffBalance': '\u0417\u0430\u0431\u0430\u043b\u0430\u043d\u0441\u043e\u0432\u044b\u0439', 'ValueType': '\u0422\u0438\u043f\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f',
    'ThisNode': '\u042d\u0442\u043e\u0442\u0423\u0437\u0435\u043b', 'SentNo': '\u041d\u043e\u043c\u0435\u0440\u041e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u043d\u043e\u0433\u043e', 'ReceivedNo': '\u041d\u043e\u043c\u0435\u0440\u041f\u0440\u0438\u043d\u044f\u0442\u043e\u0433\u043e',
    'Started': '\u0421\u0442\u0430\u0440\u0442\u043e\u0432\u0430\u043d', 'Completed': '\u0417\u0430\u0432\u0435\u0440\u0448\u0435\u043d', 'HeadTask': '\u0412\u0435\u0434\u0443\u0449\u0430\u044f\u0417\u0430\u0434\u0430\u0447\u0430', 'Executed': '\u0412\u044b\u043f\u043e\u043b\u043d\u0435\u043d\u0430',
    'RoutePoint': '\u0422\u043e\u0447\u043a\u0430\u041c\u0430\u0440\u0448\u0440\u0443\u0442\u0430', 'BusinessProcess': '\u0411\u0438\u0437\u043d\u0435\u0441\u041f\u0440\u043e\u0446\u0435\u0441\u0441', 'ActionPeriodIsBasic': '\u041f\u0435\u0440\u0438\u043e\u0434\u0414\u0435\u0439\u0441\u0442\u0432\u0438\u044f\u0411\u0430\u0437\u043e\u0432\u044b\u0439',
}
STD_TABULAR_BY_TYPE = {
    'ChartOfAccounts': ['ExtDimensionTypes', '\u0412\u0438\u0434\u044b\u0421\u0443\u0431\u043a\u043e\u043d\u0442\u043e'],
    'ChartOfCalculationTypes': ['BaseCalculationTypes', 'LeadingCalculationTypes', 'DisplacingCalculationTypes',
                                '\u0411\u0430\u0437\u043e\u0432\u044b\u0435\u0412\u0438\u0434\u044b\u0420\u0430\u0441\u0447\u0435\u0442\u0430', '\u0412\u0435\u0434\u0443\u0449\u0438\u0435\u0412\u0438\u0434\u044b\u0420\u0430\u0441\u0447\u0435\u0442\u0430', '\u0412\u044b\u0442\u0435\u0441\u043d\u044f\u044e\u0449\u0438\u0435\u0412\u0438\u0434\u044b\u0420\u0430\u0441\u0447\u0435\u0442\u0430'],
}
FORM_PATH_KINDS = 'Catalog|Document|ChartOfAccounts|ChartOfCharacteristicTypes|ChartOfCalculationTypes|ExchangePlan|BusinessProcess|Task'
STUB_TASK_NAME = '\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430\u0417\u0430\u0434\u0430\u0447\u0438'


class PathNode:
    """Узел дерева путей формы; имена 1С регистронезависимы, сохраняется первое написание."""
    def __init__(self):
        self.children = {}
        self.names = {}
        self.is_tabular = False

    def child(self, name):
        key = name.casefold()
        if key not in self.children:
            self.children[key] = PathNode()
            self.names[key] = name
        return self.children[key]


STD_REG_COLS = ('LineNumber', 'Period', 'Recorder', 'Active', 'RecordType')


def config_type_keys(type_texts):
    keys = []
    for tx in type_texts:
        m = re.fullmatch(r'(?:cfg:|d\dp1:)(%s)(?:Object|Ref)\.(\w+)' % FORM_PATH_KINDS, tx or '')
        if m:
            keys.append(f'{m.group(1)}.{m.group(2)}')
    return keys


def scan_own_members(source_dir):
    """Реквизиты самой обработки/отчёта ссылочного типа: {имя объекта: {"Реквизит"|"ТЧ.Колонка": ключи}}."""
    import xml.etree.ElementTree as ET
    m_ns = '{http://v8.1c.ru/8.3/MDClasses}'
    v8_ns = '{http://v8.1c.ru/8.1/data/core}'
    result = {}

    def member_keys(el):
        return config_type_keys([t.text for t in el.findall(f'{m_ns}Properties/{m_ns}Type/{v8_ns}Type')])

    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if not fn.lower().endswith('.xml') or fn == 'Form.xml':
                continue
            try:
                with open(os.path.join(dirpath, fn), 'r', encoding='utf-8-sig') as fh:
                    content = fh.read()
                if not re.search(r'<(ExternalDataProcessor|ExternalReport)[ >]', content):
                    continue
                own = list(ET.fromstring(content))[0]
            except Exception:
                continue
            members = {}
            for a in own.findall(f'{m_ns}ChildObjects/{m_ns}Attribute'):
                keys = member_keys(a)
                if keys:
                    members[a.findtext(f'{m_ns}Properties/{m_ns}Name')] = keys
            for ts_el in own.findall(f'{m_ns}ChildObjects/{m_ns}TabularSection'):
                ts_name = ts_el.findtext(f'{m_ns}Properties/{m_ns}Name')
                for a in ts_el.findall(f'{m_ns}ChildObjects/{m_ns}Attribute'):
                    keys = member_keys(a)
                    if keys:
                        members[f"{ts_name}.{a.findtext(f'{m_ns}Properties/{m_ns}Name')}"] = keys
            result[own.findtext(f'{m_ns}Properties/{m_ns}Name')] = members
    return result


def scan_object_paths(source_dir, type_map, register_columns):
    """Реквизиты объектов, на которые ссылаются пути формы: платформа сверяет DataPath с метаданными.
    Возвращает {"Вид.Имя": PathNode}."""
    import xml.etree.ElementTree as ET
    f_ns = '{http://v8.1c.ru/8.3/xcf/logform}'
    v8_ns = '{http://v8.1c.ru/8.1/data/core}'
    path_re = re.compile(r'<(?:\w+:)?\w*DataPath>([^<]+)<')
    table_re = re.compile(r'(%s)\.(\w+)' % FORM_PATH_KINDS)
    register_re = re.compile(r'(InformationRegister|AccumulationRegister|AccountingRegister|CalculationRegister)\.(\w+)')
    own_members = scan_own_members(source_dir)
    object_paths = {}

    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if fn != 'Form.xml':
                continue
            try:
                with open(os.path.join(dirpath, fn), 'r', encoding='utf-8-sig') as fh:
                    content = fh.read()
                if '<Attributes>' not in content:
                    continue
                root = ET.fromstring(content)
            except Exception:
                continue

            # Начало пути (без учёта регистра) -> куда ведёт: объект или регистр
            roots = {}

            def add_root(prefix, key, register=False):
                roots.setdefault(prefix.casefold(), []).append({'key': key, 'register': register})

            attrs_node = root.find(f'{f_ns}Attributes')
            for attr_node in (attrs_node if attrs_node is not None else []):
                if attr_node.tag != f'{f_ns}Attribute':
                    continue
                attr_name = attr_node.get('name', '')
                type_texts = [t.text for t in attr_node.findall(f'{f_ns}Type/{v8_ns}Type')]
                for k in config_type_keys(type_texts):
                    add_root(attr_name, k)
                for tx in type_texts:
                    m = re.search(r'(?:External)?(?:DataProcessor|Report)Object\.(\w+)$', tx or '')
                    if m and m.group(1) in own_members:
                        for mn, keys in own_members[m.group(1)].items():
                            for k in keys:
                                add_root(f'{attr_name}.{mn}', k)
                for col in attr_node.findall(f'{f_ns}Columns/{f_ns}Column'):
                    for k in config_type_keys([t.text for t in col.findall(f'{f_ns}Type/{v8_ns}Type')]):
                        add_root(f"{attr_name}.{col.get('name', '')}", k)
                # Основная таблица динамического списка должна существовать, поля списка — её реквизиты
                mt = attr_node.find(f'{f_ns}Settings/{f_ns}MainTable')
                if mt is not None:
                    m = table_re.fullmatch(mt.text or '')
                    rm = register_re.fullmatch(mt.text or '')
                    if m:
                        k = f'{m.group(1)}.{m.group(2)}'
                        add_root(attr_name, k)
                    elif rm:
                        k = f'{rm.group(1)}.{rm.group(2)}'
                        type_map.setdefault(rm.group(1), {})[rm.group(2)] = True
                        register_columns.setdefault(k, {})
                        add_root(attr_name, k, True)
            if not roots:
                continue
            for entries in roots.values():
                for e in entries:
                    if not e['register']:
                        object_paths.setdefault(e['key'], PathNode())

            for m in path_re.finditer(content):
                segs = m.group(1).replace('~', '').split('.')
                if any(not re.fullmatch(r'\w+', s) for s in segs):
                    continue
                # Самое длинное начало пути: остаток — реквизиты того объекта, куда оно ведёт
                for n in range(min(len(segs) - 1, 3), 0, -1):
                    prefix = '.'.join(segs[:n]).casefold()
                    if prefix not in roots:
                        continue
                    for e in roots[prefix]:
                        if e['register']:
                            if segs[n] not in STD_REG_COLS:
                                register_columns[e['key']][segs[n]] = True
                            continue
                        node = object_paths[e['key']]
                        for s in segs[n:]:
                            node = node.child(s)
                    break
            # Таблица на <корень>.<имя> — табличная часть; иная вложенность — реквизит-ссылка
            for table in root.iter(f'{f_ns}Table'):
                dp = table.find(f'{f_ns}DataPath')
                if dp is None:
                    continue
                segs = (dp.text or '').replace('~', '').split('.')
                if len(segs) < 2:
                    continue
                for e in roots.get('.'.join(segs[:-1]).casefold(), []):
                    if not e['register']:
                        object_paths[e['key']].child(segs[-1]).is_tabular = True
    return object_paths


def merge_path_tree(target, source):
    if source.is_tabular:
        target.is_tabular = True
    for low, node in source.children.items():
        merge_path_tree(target.child(source.names[low]), node)


def convert_manual_query_lists(text):
    """Запрос динамического списка платформа сверяет по типам настоящих таблиц, и на заглушке исправная
    форма получила бы отказ. В проверочной копии запрос заменяется запросом-константой с теми же
    колонками: модули проверяются как обычно, а сам запрос сверит сборка на настоящей базе."""
    head_re = r'<Attribute name="([^"]+)"(?:(?!</Attribute>).)*?<ManualQuery>true</ManualQuery>'
    # Ключ строки у запроса-константы — номер, и стандартной картинки у списка нет
    for m in list(re.finditer(head_re, text, re.S)):
        text = re.sub(r'\s*<RowPictureDataPath>~?' + re.escape(m.group(1)) + r'\.DefaultPicture</RowPictureDataPath>', '', text)
    source = text

    def convert(m):
        columns = {}
        for p in re.finditer(r'<(?:\w+:)?\w*DataPath>~?' + re.escape(m.group(1)) + r'\.(\w+)', source):
            if p.group(1) != 'DefaultPicture':
                columns[p.group(1)] = True
        fields = ', '.join('&quot;&quot; \u041a\u0410\u041a ' + c for c in columns) or '&quot;&quot; \u041a\u0410\u041a \u041f\u043e\u043b\u0435'
        block = re.sub(r'<QueryText>.*?</QueryText>|<QueryText/>', lambda _: '<QueryText>\u0412\u042b\u0411\u0420\u0410\u0422\u042c ' + fields + '</QueryText>', m.group(0), flags=re.S)
        block = re.sub(r'\s*<MainTable>.*?</MainTable>|\s*<KeyFields>.*?</KeyFields>|\s*<KeyType>.*?</KeyType>', '', block, flags=re.S)
        return block.replace('</QueryText>', '</QueryText><KeyType>RowNumber</KeyType>')

    return re.sub(head_re + r'(?:(?!</Attribute>).)*?</Attribute>', convert, text, flags=re.S)


def stub_catalog_name(seed):
    return '\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430_' + hashlib.md5(seed.encode('utf-8')).hexdigest()[:8]


def resolve_object_children(object_paths, type_map):
    """Раскладывает деревья путей по объектам; пустышки попадают в type_map.
    Возвращает {"Вид.Имя": {attrs, tabular, hierarchical, owner}}."""
    result = {}

    def add_catalog(name):
        type_map.setdefault('Catalog', {})[name] = True

    def member_type(owner_key, member, node):
        if not node.children:
            return 'xs:string'
        dummy = stub_catalog_name(f'{owner_key}.{member}')
        add_catalog(dummy)
        add_children(f'Catalog.{dummy}', node)
        return f'cfg:CatalogRef.{dummy}'

    def add_children(key, tree):
        kind = key[:key.index('.')]
        std = {'defaultpicture'}
        for a in STD_ATTRS_BY_TYPE.get(kind, []):
            std.add(a.casefold())
            if a in STD_ATTR_RU:
                std.add(STD_ATTR_RU[a].casefold())
        std.update(a.casefold() for a in STD_TABULAR_BY_TYPE.get(kind, []))
        if kind == 'ChartOfCharacteristicTypes':
            std.update(('isfolder', '\u044d\u0442\u043e\u0433\u0440\u0443\u043f\u043f\u0430'))

        # Родитель и ссылка — тот же объект: их реквизиты принадлежат ему
        merged = True
        while merged:
            merged = False
            for self_name in ('parent', '\u0440\u043e\u0434\u0438\u0442\u0435\u043b\u044c', 'ref', '\u0441\u0441\u044b\u043b\u043a\u0430'):
                if self_name in std and self_name in tree.children and tree.children[self_name].children:
                    sub = tree.children[self_name]
                    tree.children[self_name] = PathNode()
                    merge_path_tree(tree, sub)
                    merged = True

        info = result.setdefault(key, {'attrs': {}, 'tabular': {}, 'hierarchical': False, 'owner': None})
        for low, node in tree.children.items():
            name = tree.names[low]
            if low in std:
                if low in ('parent', '\u0440\u043e\u0434\u0438\u0442\u0435\u043b\u044c', 'isfolder', '\u044d\u0442\u043e\u0433\u0440\u0443\u043f\u043f\u0430'):
                    info['hierarchical'] = True
                if low in ('owner', '\u0432\u043b\u0430\u0434\u0435\u043b\u0435\u0446') and kind == 'Catalog':
                    if not info['owner']:
                        info['owner'] = stub_catalog_name(f'{key}.Owner')
                        add_catalog(info['owner'])
                    add_children(f"Catalog.{info['owner']}", node)
                continue
            if node.is_tabular:
                columns = info['tabular'].setdefault(low, (name, {}))[1]
                for col_low, col in node.children.items():
                    if col_low in ('linenumber', '\u043d\u043e\u043c\u0435\u0440\u0441\u0442\u0440\u043e\u043a\u0438', 'ref', '\u0441\u0441\u044b\u043b\u043a\u0430'):
                        continue
                    col_name = node.names[col_low]
                    columns[col_low] = (col_name, member_type(f'{key}.{name}', col_name, col))
            else:
                info['attrs'][low] = (name, member_type(key, name, node))

    for k, tree in object_paths.items():
        kind, name = k.split('.', 1)
        type_map.setdefault(kind, {})[name] = True
        add_children(k, tree)
    return result


def build_stub_attribute(name, type_name, is_column):
    if type_name == 'xs:string':
        type_xml = ('<v8:Type>xs:string</v8:Type><v8:StringQualifiers><v8:Length>10</v8:Length>'
                    '<v8:AllowedLength>Variable</v8:AllowedLength></v8:StringQualifiers>')
    else:
        type_xml = f'<v8:Type>{type_name}</v8:Type>'
    # У колонок табличной части значения заполнения нет: бизнес-процесс такое отвергает
    fill = '' if is_column else '<FillFromFillingValue>false</FillFromFillingValue><FillValue xsi:nil="true"/>'
    return (f'<Attribute uuid="{new_uuid()}"><Properties><Name>{name}</Name><Synonym/><Comment/><Type>{type_xml}</Type>'
            '<PasswordMode>false</PasswordMode><Format/><EditFormat/><ToolTip/><MarkNegatives>false</MarkNegatives><Mask/>'
            '<MultiLine>false</MultiLine><ExtendedEdit>false</ExtendedEdit><MinValue xsi:nil="true"/><MaxValue xsi:nil="true"/>'
            f'{fill}<FillChecking>DontCheck</FillChecking><ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems>'
            '<ChoiceParameterLinks/><ChoiceParameters/><QuickChoice>Auto</QuickChoice><CreateOnInput>Auto</CreateOnInput>'
            '<ChoiceForm/><LinkByType/><ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput><Indexing>DontIndex</Indexing>'
            '<FullTextSearch>Use</FullTextSearch><DataHistory>Use</DataHistory></Properties></Attribute>')


def build_stub_tabular_section(kind, obj, name, columns):
    gt = ''.join(
        f'<xr:GeneratedType name="{kind}{c}.{obj}.{name}" category="{c}"><xr:TypeId>{new_uuid()}</xr:TypeId>'
        f'<xr:ValueId>{new_uuid()}</xr:ValueId></xr:GeneratedType>' for c in ('TabularSection', 'TabularSectionRow'))
    cols = ''.join(build_stub_attribute(n, t, True) for n, t in columns.values())
    return (f'<TabularSection uuid="{new_uuid()}"><InternalInfo>{gt}</InternalInfo><Properties><Name>{name}</Name><Synonym/>'
            f'<Comment/><ToolTip/><FillChecking>DontCheck</FillChecking></Properties><ChildObjects>{cols}</ChildObjects></TabularSection>')


NS = (
    'xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:app="http://v8.1c.ru/8.2/managed-application/core" '
    'xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config" '
    'xmlns:cmi="http://v8.1c.ru/8.2/managed-application/cmi" '
    'xmlns:ent="http://v8.1c.ru/8.1/data/enterprise" '
    'xmlns:lf="http://v8.1c.ru/8.2/managed-application/logform" '
    'xmlns:style="http://v8.1c.ru/8.1/data/ui/style" '
    'xmlns:sys="http://v8.1c.ru/8.1/data/ui/fonts/system" '
    'xmlns:v8="http://v8.1c.ru/8.1/data/core" '
    'xmlns:v8ui="http://v8.1c.ru/8.1/data/ui" '
    'xmlns:web="http://v8.1c.ru/8.1/data/ui/colors/web" '
    'xmlns:win="http://v8.1c.ru/8.1/data/ui/colors/windows" '
    'xmlns:xen="http://v8.1c.ru/8.3/xcf/enums" '
    'xmlns:xpr="http://v8.1c.ru/8.3/xcf/predef" '
    'xmlns:xr="http://v8.1c.ru/8.3/xcf/readable" '
    'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
)

CLASS_IDS = [
    "9cd510cd-abfc-11d4-9434-004095e12fc7",
    "9fcd25a0-4822-11d4-9414-008048da11f9",
    "e3687481-0a87-462c-a166-9f34594f9bba",
    "9de14907-ec23-4a07-96f0-85521cb6b53b",
    "51f2d5d8-ea4d-4064-8892-82951750031e",
    "e68182ea-4237-4383-967f-90c1e3370bc7",
    "fb282519-d103-4dd3-bc12-cb271d631dfc",
]

GT_DEFS = {
    'Catalog': [('CatalogObject','Object'),('CatalogRef','Ref'),('CatalogSelection','Selection'),('CatalogList','List'),('CatalogManager','Manager')],
    'Document': [('DocumentObject','Object'),('DocumentRef','Ref'),('DocumentSelection','Selection'),('DocumentList','List'),('DocumentManager','Manager')],
    'Enum': [('EnumRef','Ref'),('EnumManager','Manager'),('EnumList','List')],
    'ChartOfAccounts': [('ChartOfAccountsObject','Object'),('ChartOfAccountsRef','Ref'),('ChartOfAccountsSelection','Selection'),('ChartOfAccountsList','List'),('ChartOfAccountsManager','Manager'),('ChartOfAccountsExtDimensionTypes','ExtDimensionTypes'),('ChartOfAccountsExtDimensionTypesRow','ExtDimensionTypesRow')],
    'ChartOfCharacteristicTypes': [('ChartOfCharacteristicTypesObject','Object'),('ChartOfCharacteristicTypesRef','Ref'),('ChartOfCharacteristicTypesSelection','Selection'),('ChartOfCharacteristicTypesList','List'),('Characteristic','Characteristic'),('ChartOfCharacteristicTypesManager','Manager')],
    'ChartOfCalculationTypes': [('ChartOfCalculationTypesObject','Object'),('ChartOfCalculationTypesRef','Ref'),('ChartOfCalculationTypesSelection','Selection'),('ChartOfCalculationTypesList','List'),('ChartOfCalculationTypesManager','Manager'),('DisplacingCalculationTypes','DisplacingCalculationTypes'),('DisplacingCalculationTypesRow','DisplacingCalculationTypesRow'),('BaseCalculationTypes','BaseCalculationTypes'),('BaseCalculationTypesRow','BaseCalculationTypesRow'),('LeadingCalculationTypes','LeadingCalculationTypes'),('LeadingCalculationTypesRow','LeadingCalculationTypesRow')],
    'ExchangePlan': [('ExchangePlanObject','Object'),('ExchangePlanRef','Ref'),('ExchangePlanSelection','Selection'),('ExchangePlanList','List'),('ExchangePlanManager','Manager')],
    'BusinessProcess': [('BusinessProcessObject','Object'),('BusinessProcessRef','Ref'),('BusinessProcessSelection','Selection'),('BusinessProcessList','List'),('BusinessProcessManager','Manager'),('BusinessProcessRoutePointRef','RoutePointRef')],
    'Task': [('TaskObject','Object'),('TaskRef','Ref'),('TaskSelection','Selection'),('TaskList','List'),('TaskManager','Manager')],
    'InformationRegister': [('InformationRegisterRecord','Record'),('InformationRegisterManager','Manager'),('InformationRegisterSelection','Selection'),('InformationRegisterList','List'),('InformationRegisterRecordSet','RecordSet'),('InformationRegisterRecordKey','RecordKey'),('InformationRegisterRecordManager','RecordManager')],
    'AccumulationRegister': [('AccumulationRegisterRecord','Record'),('AccumulationRegisterManager','Manager'),('AccumulationRegisterSelection','Selection'),('AccumulationRegisterList','List'),('AccumulationRegisterRecordSet','RecordSet'),('AccumulationRegisterRecordKey','RecordKey')],
    'AccountingRegister': [('AccountingRegisterRecord','Record'),('AccountingRegisterManager','Manager'),('AccountingRegisterSelection','Selection'),('AccountingRegisterExtDimensions','ExtDimensions'),('AccountingRegisterList','List'),('AccountingRegisterRecordSet','RecordSet'),('AccountingRegisterRecordKey','RecordKey')],
    'CalculationRegister': [('CalculationRegisterRecord','Record'),('CalculationRegisterManager','Manager'),('CalculationRegisterSelection','Selection'),('CalculationRegisterList','List'),('CalculationRegisterRecordSet','RecordSet'),('CalculationRegisterRecordKey','RecordKey')],
    'DefinedType': [('DefinedType','DefinedType')],
}

META_INFO = {
    'Catalog': ('Catalog', 'Catalogs'),
    'Document': ('Document', 'Documents'),
    'Enum': ('Enum', 'Enums'),
    'ChartOfAccounts': ('ChartOfAccounts', 'ChartsOfAccounts'),
    'ChartOfCharacteristicTypes': ('ChartOfCharacteristicTypes', 'ChartsOfCharacteristicTypes'),
    'ChartOfCalculationTypes': ('ChartOfCalculationTypes', 'ChartsOfCalculationTypes'),
    'ExchangePlan': ('ExchangePlan', 'ExchangePlans'),
    'BusinessProcess': ('BusinessProcess', 'BusinessProcesses'),
    'Task': ('Task', 'Tasks'),
    'InformationRegister': ('InformationRegister', 'InformationRegisters'),
    'AccumulationRegister': ('AccumulationRegister', 'AccumulationRegisters'),
    'AccountingRegister': ('AccountingRegister', 'AccountingRegisters'),
    'CalculationRegister': ('CalculationRegister', 'CalculationRegisters'),
    'DefinedType': ('DefinedType', 'DefinedTypes'),
}

STD_ATTRS_BY_TYPE = {
    'Catalog': ['PredefinedDataName','Predefined','Ref','DeletionMark','IsFolder','Owner','Parent','Description','Code'],
    'Document': ['Posted','Ref','DeletionMark','Date','Number'],
    'Enum': ['Order','Ref'],
    'ChartOfAccounts': ['PredefinedDataName','Predefined','Ref','DeletionMark','Description','Code','Parent','Order','Type','OffBalance'],
    'ChartOfCharacteristicTypes': ['PredefinedDataName','Predefined','Ref','DeletionMark','Description','Code','Parent','ValueType'],
    'ChartOfCalculationTypes': ['PredefinedDataName','Predefined','Ref','DeletionMark','Description','Code','ActionPeriodIsBasic'],
    'ExchangePlan': ['Ref','DeletionMark','Code','Description','ThisNode','SentNo','ReceivedNo'],
    'BusinessProcess': ['Ref','DeletionMark','Date','Number','Started','Completed','HeadTask'],
    'Task': ['Ref','DeletionMark','Date','Number','Executed','Description','RoutePoint','BusinessProcess'],
    'InformationRegister': ['Active','LineNumber','Recorder','Period'],
    'AccumulationRegister': ['Active','LineNumber','Recorder','Period'],
    'AccountingRegister': ['Active','Period','Recorder','LineNumber','Account'],
    'CalculationRegister': ['Active','Recorder','LineNumber','RegistrationPeriod','CalculationType','ReversingEntry'],
}

STD_ATTR_BODY = """\t\t\t\t<xr:LinkByType/>
\t\t\t\t<xr:FillChecking>DontCheck</xr:FillChecking>
\t\t\t\t<xr:MultiLine>false</xr:MultiLine>
\t\t\t\t<xr:FillFromFillingValue>false</xr:FillFromFillingValue>
\t\t\t\t<xr:CreateOnInput>Auto</xr:CreateOnInput>
\t\t\t\t<xr:MaxValue xsi:nil="true"/>
\t\t\t\t<xr:ToolTip/>
\t\t\t\t<xr:ExtendedEdit>false</xr:ExtendedEdit>
\t\t\t\t<xr:Format/>
\t\t\t\t<xr:ChoiceForm/>
\t\t\t\t<xr:QuickChoice>Auto</xr:QuickChoice>
\t\t\t\t<xr:ChoiceHistoryOnInput>Auto</xr:ChoiceHistoryOnInput>
\t\t\t\t<xr:EditFormat/>
\t\t\t\t<xr:PasswordMode>false</xr:PasswordMode>
\t\t\t\t<xr:DataHistory>Use</xr:DataHistory>
\t\t\t\t<xr:MarkNegatives>false</xr:MarkNegatives>
\t\t\t\t<xr:MinValue xsi:nil="true"/>
\t\t\t\t<xr:Synonym/>
\t\t\t\t<xr:Comment/>
\t\t\t\t<xr:FullTextSearch>Use</xr:FullTextSearch>
\t\t\t\t<xr:ChoiceParameterLinks/>
\t\t\t\t<xr:FillValue xsi:nil="true"/>
\t\t\t\t<xr:Mask/>
\t\t\t\t<xr:ChoiceParameters/>"""


def build_std_attrs(meta_type):
    attrs = STD_ATTRS_BY_TYPE.get(meta_type)
    if not attrs:
        return ''
    lines = ['\t\t\t<StandardAttributes>']
    for a in attrs:
        lines.append(f'\t\t\t\t<xr:StandardAttribute name="{a}">')
        lines.append(STD_ATTR_BODY)
        lines.append(f'\t\t\t\t</xr:StandardAttribute>')
    lines.append('\t\t\t</StandardAttributes>')
    return '\n'.join(lines) + '\n'


def build_internal_info(meta_type, obj_name):
    gts = GT_DEFS.get(meta_type)
    if not gts:
        return ''
    lines = ['\t\t<InternalInfo>']
    if meta_type == 'ExchangePlan':
        lines.append(f'\t\t\t<xr:ThisNode>{new_uuid()}</xr:ThisNode>')
    for prefix, cat in gts:
        full = f'{prefix}.{obj_name}'
        lines.append(f'\t\t\t<xr:GeneratedType name="{full}" category="{cat}">')
        lines.append(f'\t\t\t\t<xr:TypeId>{new_uuid()}</xr:TypeId>')
        lines.append(f'\t\t\t\t<xr:ValueId>{new_uuid()}</xr:ValueId>')
        lines.append(f'\t\t\t</xr:GeneratedType>')
    lines.append('\t\t</InternalInfo>')
    return '\n'.join(lines)


# Properties templates per type — returns the Properties content (without <Properties> tags)
PROPS = {}

PROPS['Catalog'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<Hierarchical>false</Hierarchical>
\t\t\t<HierarchyType>HierarchyFoldersAndItems</HierarchyType>
\t\t\t<LimitLevelCount>false</LimitLevelCount>
\t\t\t<LevelCount>2</LevelCount>
\t\t\t<FoldersOnTop>true</FoldersOnTop>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<Owners/>
\t\t\t<SubordinationUse>ToItems</SubordinationUse>
\t\t\t<CodeLength>9</CodeLength>
\t\t\t<DescriptionLength>25</DescriptionLength>
\t\t\t<CodeType>String</CodeType>
\t\t\t<CodeAllowedLength>Variable</CodeAllowedLength>
\t\t\t<CodeSeries>WholeCatalog</CodeSeries>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<Autonumbering>true</Autonumbering>
\t\t\t<DefaultPresentation>AsDescription</DefaultPresentation>
{sa}\t\t\t<Characteristics/>
\t\t\t<PredefinedDataUpdate>Auto</PredefinedDataUpdate>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultFolderForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<DefaultFolderChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryFolderForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<AuxiliaryFolderChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['Enum'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
{sa}\t\t\t<Characteristics/>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>"""

PROPS['InformationRegister'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<DefaultRecordForm/>
\t\t\t<DefaultListForm/>
\t\t\t<AuxiliaryRecordForm/>
\t\t\t<AuxiliaryListForm/>
{sa}\t\t\t<InformationRegisterPeriodicity>Nonperiodical</InformationRegisterPeriodicity>
\t\t\t<WriteMode>Independent</WriteMode>
\t\t\t<MainFilterOnPeriod>false</MainFilterOnPeriod>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<EnableTotalsSliceFirst>false</EnableTotalsSliceFirst>
\t\t\t<EnableTotalsSliceLast>false</EnableTotalsSliceLast>
\t\t\t<RecordPresentation/>
\t\t\t<ExtendedRecordPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['AccumulationRegister'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<DefaultListForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<RegisterType>Balance</RegisterType>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
{sa}\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<EnableTotalsSplitting>true</EnableTotalsSplitting>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>"""

PROPS['AccountingRegister'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<DefaultListForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<ChartOfAccounts/>
\t\t\t<Correspondence>false</Correspondence>
{sa}\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<EnableTotalsSplitting>true</EnableTotalsSplitting>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>"""

PROPS['CalculationRegister'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<DefaultListForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<ChartOfCalculationTypes/>
{sa}\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>"""

PROPS['ChartOfAccounts'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<CodeMask/>
\t\t\t<CodeLength>20</CodeLength>
\t\t\t<DescriptionLength>100</DescriptionLength>
\t\t\t<CodeSeries>WholeChartOfAccounts</CodeSeries>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<DefaultPresentation>AsDescription</DefaultPresentation>
{sa}\t\t\t<Characteristics/>
\t\t\t<PredefinedDataUpdate>Auto</PredefinedDataUpdate>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<AutoOrderByCode>true</AutoOrderByCode>
\t\t\t<OrderLength>5</OrderLength>
\t\t\t<MaxExtDimensionCount>0</MaxExtDimensionCount>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<ExtDimensionTypes/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['ChartOfCharacteristicTypes'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<CodeLength>9</CodeLength>
\t\t\t<CodeAllowedLength>Variable</CodeAllowedLength>
\t\t\t<DescriptionLength>25</DescriptionLength>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<Autonumbering>true</Autonumbering>
\t\t\t<DefaultPresentation>AsDescription</DefaultPresentation>
\t\t\t<CharacteristicExtValues/>
\t\t\t<Type>
\t\t\t\t<v8:Type>xs:boolean</v8:Type>
\t\t\t\t<v8:Type>xs:string</v8:Type>
\t\t\t\t<v8:StringQualifiers>
\t\t\t\t\t<v8:Length>0</v8:Length>
\t\t\t\t\t<v8:AllowedLength>Variable</v8:AllowedLength>
\t\t\t\t</v8:StringQualifiers>
\t\t\t\t<v8:Type>xs:decimal</v8:Type>
\t\t\t\t<v8:NumberQualifiers>
\t\t\t\t\t<v8:Digits>15</v8:Digits>
\t\t\t\t\t<v8:FractionDigits>2</v8:FractionDigits>
\t\t\t\t\t<v8:AllowedSign>Any</v8:AllowedSign>
\t\t\t\t</v8:NumberQualifiers>
\t\t\t\t<v8:Type>xs:dateTime</v8:Type>
\t\t\t\t<v8:DateQualifiers>
\t\t\t\t\t<v8:DateFractions>DateTime</v8:DateFractions>
\t\t\t\t</v8:DateQualifiers>
\t\t\t</Type>
\t\t\t<Hierarchical>false</Hierarchical>
\t\t\t<FoldersOnTop>true</FoldersOnTop>
{sa}\t\t\t<Characteristics/>
\t\t\t<PredefinedDataUpdate>Auto</PredefinedDataUpdate>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultFolderForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<DefaultFolderChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryFolderForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<AuxiliaryFolderChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['ChartOfCalculationTypes'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<CodeLength>9</CodeLength>
\t\t\t<DescriptionLength>25</DescriptionLength>
\t\t\t<CodeType>String</CodeType>
\t\t\t<CodeAllowedLength>Variable</CodeAllowedLength>
\t\t\t<DefaultPresentation>AsDescription</DefaultPresentation>
{sa}\t\t\t<Characteristics/>
\t\t\t<PredefinedDataUpdate>Auto</PredefinedDataUpdate>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DependenceOnCalculationTypes>DontUse</DependenceOnCalculationTypes>
\t\t\t<BaseCalculationTypes/>
\t\t\t<ActionPeriodUse>false</ActionPeriodUse>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['ExchangePlan'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<CodeLength>9</CodeLength>
\t\t\t<DescriptionLength>25</DescriptionLength>
\t\t\t<CodeAllowedLength>Variable</CodeAllowedLength>
{sa}\t\t\t<DefaultPresentation>AsDescription</DefaultPresentation>
\t\t\t<Characteristics/>
\t\t\t<PredefinedDataUpdate>Auto</PredefinedDataUpdate>
\t\t\t<EditType>InDialog</EditType>
\t\t\t<QuickChoice>true</QuickChoice>
\t\t\t<ChoiceMode>BothWays</ChoiceMode>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DistributedInfoBase>false</DistributedInfoBase>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['BusinessProcess'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<NumberType>String</NumberType>
\t\t\t<NumberLength>11</NumberLength>
\t\t\t<NumberAllowedLength>Variable</NumberAllowedLength>
\t\t\t<NumberPeriodicity>Year</NumberPeriodicity>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<Autonumbering>true</Autonumbering>
{sa}\t\t\t<Characteristics/>
\t\t\t<Task>Task.{STUB_TASK_NAME}</Task>
\t\t\t<CreateTaskInPrivilegedMode>false</CreateTaskInPrivilegedMode>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['Task'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<Numerator/>
\t\t\t<NumberType>String</NumberType>
\t\t\t<NumberLength>11</NumberLength>
\t\t\t<NumberAllowedLength>Variable</NumberAllowedLength>
\t\t\t<NumberPeriodicity>Year</NumberPeriodicity>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<Autonumbering>true</Autonumbering>
\t\t\t<DescriptionLength>25</DescriptionLength>
{sa}\t\t\t<Characteristics/>
\t\t\t<InputByString/>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<BasedOn/>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<Addressing/>
\t\t\t<MainAddressingAttribute/>
\t\t\t<CurrentUserAlias/>
\t\t\t<CurrentUserValue/>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""

PROPS['DefinedType'] = lambda n, sa: f"""\t\t\t<Name>{n}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<Type>
\t\t\t\t<v8:Type>xs:string</v8:Type>
\t\t\t\t<v8:StringQualifiers>
\t\t\t\t\t<v8:Length>0</v8:Length>
\t\t\t\t\t<v8:AllowedLength>Variable</v8:AllowedLength>
\t\t\t\t</v8:StringQualifiers>
\t\t\t</Type>"""


def build_doc_props(obj_name, std_attrs, reg_records_xml):
    return f"""\t\t\t<Name>{obj_name}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<UseStandardCommands>false</UseStandardCommands>
\t\t\t<Numerator/>
\t\t\t<NumberType>String</NumberType>
\t\t\t<NumberLength>11</NumberLength>
\t\t\t<NumberAllowedLength>Variable</NumberAllowedLength>
\t\t\t<NumberPeriodicity>Year</NumberPeriodicity>
\t\t\t<CheckUnique>false</CheckUnique>
\t\t\t<Autonumbering>true</Autonumbering>
{std_attrs}\t\t\t<Characteristics/>
\t\t\t<BasedOn/>
\t\t\t<InputByString/>
\t\t\t<CreateOnInput>DontUse</CreateOnInput>
\t\t\t<SearchStringModeOnInputByString>Begin</SearchStringModeOnInputByString>
\t\t\t<FullTextSearchOnInputByString>DontUse</FullTextSearchOnInputByString>
\t\t\t<ChoiceDataGetModeOnInputByString>Directly</ChoiceDataGetModeOnInputByString>
\t\t\t<DefaultObjectForm/>
\t\t\t<DefaultListForm/>
\t\t\t<DefaultChoiceForm/>
\t\t\t<AuxiliaryObjectForm/>
\t\t\t<AuxiliaryListForm/>
\t\t\t<AuxiliaryChoiceForm/>
\t\t\t<Posting>Allow</Posting>
\t\t\t<RealTimePosting>Deny</RealTimePosting>
\t\t\t<RegisterRecordsDeletion>AutoDelete</RegisterRecordsDeletion>
\t\t\t<RegisterRecordsWritingOnPost>WriteModified</RegisterRecordsWritingOnPost>
\t\t\t<SequenceFilling>AutoFill</SequenceFilling>
\t\t\t{reg_records_xml}
\t\t\t<PostInPrivilegedMode>true</PostInPrivilegedMode>
\t\t\t<UnpostInPrivilegedMode>true</UnpostInPrivilegedMode>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<DataLockFields/>
\t\t\t<DataLockControlMode>Automatic</DataLockControlMode>
\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t<ObjectPresentation/>
\t\t\t<ExtendedObjectPresentation/>
\t\t\t<ListPresentation/>
\t\t\t<ExtendedListPresentation/>
\t\t\t<Explanation/>
\t\t\t<ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t<DataHistory>DontUse</DataHistory>
\t\t\t<UpdateDataHistoryImmediatelyAfterWrite>false</UpdateDataHistoryImmediatelyAfterWrite>
\t\t\t<ExecuteAfterWriteDataHistoryVersionProcessing>false</ExecuteAfterWriteDataHistoryVersionProcessing>"""


def write_bom(path, content):
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        f.write(content)


# --- Внедрение проверяемого объекта в конфигурацию-заглушку ---
# Платформа не умеет проверять внешнюю обработку: /LoadExternalDataProcessorOrReportFromFiles
# только упаковывает XML и модули не компилирует. Зато она проверяет объект КОНФИГУРАЦИИ, а
# внешняя обработка отличается от него немногим (замер 8.3.24): корневым тегом, именем
# порождаемого объектного типа и отсутствием типа менеджера. Правим ровно эти точки и переносим
# остальное как есть — под проверку попадает всё, что написал автор, включая реквизиты, формы и
# макеты, а формат может расти без правок здесь.
#
# Подстановка типа делается ТОЛЬКО в .xml (это DefaultForm и основной реквизит формы); в .bsl
# такой же текст был бы кодом, и трогать его нельзя.
GUID_RE = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')


def retag_refs(text, ext_tag, cfg_tag):
    # Только префикс вида объекта в начале квалифицированного имени. Глобальная замена подстроки
    # резала бы и имя самого объекта, если оно оканчивается так же (ПриёмкаExternalReport), —
    # ссылка расходилась с именем, и заглушка не грузилась.
    return re.sub(r'(?<![\w.])%s(Object)?\.' % ext_tag,
                  lambda m: cfg_tag + (m.group(1) or '') + '.', text)


def add_source_object_to_config(source_xml, cfg_dir):
    # Копия объекта живёт в конфигурации базы, а следом в ту же базу грузится исходник как ВНЕШНЯЯ
    # обработка. С одинаковыми идентификаторами платформа путает их и через раз отвечает «Исключение
    # XDTO при чтении файла» на исправном исходнике — поэтому у копии все GUID свои, но согласованные
    # между её файлами (ссылки внутри объекта идут по идентификатору).
    guid_map = {}

    def reissue(text):
        def sub(m):
            k = m.group(0).lower()
            if k not in guid_map:
                guid_map[k] = new_uuid()
            return guid_map[k]
        return GUID_RE.sub(sub, text)

    with io.open(source_xml, encoding='utf-8-sig') as fh:
        text = fh.read()
    if re.search(r'<ExternalDataProcessor[\s>]', text):
        ext_tag, cfg_tag, folder = 'ExternalDataProcessor', 'DataProcessor', 'DataProcessors'
    elif re.search(r'<ExternalReport[\s>]', text):
        ext_tag, cfg_tag, folder = 'ExternalReport', 'Report', 'Reports'
    else:
        return None

    m = re.search(r'<Name>([^<]+)</Name>', text)
    name = m.group(1) if m else os.path.splitext(os.path.basename(source_xml))[0]

    conv = reissue(text)
    conv = conv.replace('<%s ' % ext_tag, '<%s ' % cfg_tag).replace('<%s>' % ext_tag, '<%s>' % cfg_tag)
    conv = conv.replace('</%s>' % ext_tag, '</%s>' % cfg_tag)
    conv = retag_refs(conv, ext_tag, cfg_tag)

    # Тип менеджера у внешней обработки не объявлен, а объекту конфигурации он обязателен:
    # без него платформа отвечает «отсутствует один или более типов объекта».
    mgr = ('\t\t\t<xr:GeneratedType name="%sManager.%s" category="Manager">\r\n' % (cfg_tag, name) +
           '\t\t\t\t<xr:TypeId>%s</xr:TypeId>\r\n' % new_uuid() +
           '\t\t\t\t<xr:ValueId>%s</xr:ValueId>\r\n' % new_uuid() +
           '\t\t\t</xr:GeneratedType>\r\n')
    if '</InternalInfo>' in conv:
        conv = re.sub(r'\s*</InternalInfo>', lambda _m: '\r\n' + mgr + '\t\t</InternalInfo>', conv, count=1)
    else:
        obj_type = ('\t\t\t<xr:GeneratedType name="%sObject.%s" category="Object">\r\n' % (cfg_tag, name) +
                    '\t\t\t\t<xr:TypeId>%s</xr:TypeId>\r\n' % new_uuid() +
                    '\t\t\t\t<xr:ValueId>%s</xr:ValueId>\r\n' % new_uuid() +
                    '\t\t\t</xr:GeneratedType>\r\n')
        conv = re.sub('(<%s[^>]*>)' % cfg_tag,
                      lambda m2: m2.group(1) + '\r\n\t\t<InternalInfo>\r\n' + obj_type + mgr + '\t\t</InternalInfo>',
                      conv, count=1)

    obj_dir = os.path.join(cfg_dir, folder)
    os.makedirs(obj_dir, exist_ok=True)
    write_bom(os.path.join(obj_dir, '%s.xml' % name), conv)

    # Содержимое объекта — как есть; в XML та же подстановка типа, .bsl копируются байт в байт.
    src_content = os.path.join(os.path.dirname(source_xml), name)
    if os.path.isdir(src_content):
        dst_content = os.path.join(obj_dir, name)
        for root, _dirs, files in os.walk(src_content):
            for fname in files:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, src_content)
                dst = os.path.join(dst_content, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.splitext(fname)[1].lower() == '.xml':
                    with io.open(full, encoding='utf-8-sig') as fh:
                        t = fh.read()
                    t = reissue(t)
                    t = retag_refs(t, ext_tag, cfg_tag)
                    if os.path.basename(dst) == 'Form.xml':
                        t = convert_manual_query_lists(t)
                    write_bom(dst, t)
                else:
                    shutil.copyfile(full, dst)

    return {'tag': cfg_tag, 'name': name}


# --- Общие модули целевой конфигурации, к которым обращается код ---
# Проверка модулей (замер 8.3.24, 8.3.27) требует от общего модуля только двух вещей: чтобы он
# существовал и был доступен в контексте вызова. Методы, их экспорт и число параметров она не
# сверяет. Поэтому двойнику хватает имени и флагов контекста из настоящей выгрузки, тело пустое,
# и зависимости модуля за ним не тянутся. Двойник получает только имя, которое есть в выгрузке:
# неизвестное имя остаётся ошибкой проверки, а не угадывается.

COMMON_MODULE_FLAGS = ['Global', 'ClientManagedApplication', 'Server', 'ExternalConnection',
                       'ClientOrdinaryApplication', 'ServerCall', 'Privileged']


def remove_bsl_noise(code):
    # Код без строковых литералов и комментариев: слова в них — не обращения к модулям.
    out = []
    for line in re.split(r'\r?\n', code):
        # Продолжение многострочной строки («|ВЫБРАТЬ …»): литерал до закрывающей кавычки, после
        # неё может идти код («|ГДЕ …"; Х = Модуль.Метод();»).
        line = re.sub(r'^\s*\|(?:[^"]|"")*("|$)', '""', line)
        # Литерал до закрывающей кавычки или, если строка продолжится ниже, до конца строки.
        line = re.sub(r'"(?:[^"]|"")*("|$)', '""', line)
        ci = line.find('//')
        if ci >= 0:
            line = line[:ci]
        out.append(line)
    return '\n'.join(out) + '\n'


def scan_common_modules(source_dir, config_src):
    """\u0418\u043c\u044f \u0438\u0437 \u0432\u044b\u0433\u0440\u0443\u0437\u043a\u0438 -> {\u0444\u043b\u0430\u0433: 'true'|'false'} \u0434\u043b\u044f \u043e\u0431\u0449\u0438\u0445 \u043c\u043e\u0434\u0443\u043b\u0435\u0439, \u043a \u043a\u043e\u0442\u043e\u0440\u044b\u043c \u043e\u0431\u0440\u0430\u0449\u0430\u0435\u0442\u0441\u044f \u043a\u043e\u0434."""
    result = {}
    if not config_src:
        return result
    cm_dir = os.path.join(config_src, 'CommonModules')
    if not os.path.isdir(cm_dir):
        print('WARNING: \u0432 -ConfigSrc \u043d\u0435\u0442 \u043a\u0430\u0442\u0430\u043b\u043e\u0433\u0430 CommonModules: %s' % config_src)
        return result
    # Идентификаторы 1С регистронезависимы — и имена модулей в коде тоже.
    known = {}
    for fn in os.listdir(cm_dir):
        full = os.path.join(cm_dir, fn)
        if fn.lower().endswith('.xml') and os.path.isfile(full):
            known[os.path.splitext(fn)[0].casefold()] = full
    used = set()
    for root, _dirs, files in os.walk(source_dir):
        for fn in files:
            if not fn.lower().endswith('.bsl'):
                continue
            # Битые байты (файл не в UTF-8) заменяются, как в PS-мастере, а не валят заглушку.
            with open(os.path.join(root, fn), 'r', encoding='utf-8-sig', errors='replace') as fh:
                code = remove_bsl_noise(fh.read())
            for m in re.finditer(r'(?<![\w.])([^\W\d]\w*)\s*\.', code):
                used.add(m.group(1).casefold())
    names = sorted(os.path.splitext(os.path.basename(known[u]))[0] for u in used if u in known)
    for n in names:
        with open(known[n.casefold()], 'r', encoding='utf-8-sig') as fh:
            t = fh.read()
        flags = {}
        for fl in COMMON_MODULE_FLAGS:
            m = re.search(r'<%s>(true|false)</%s>' % (fl, fl), t, re.IGNORECASE)
            flags[fl] = m.group(1).lower() if m else 'false'
        result[n] = flags
    if result:
        print('\u041e\u0431\u0449\u0438\u0435 \u043c\u043e\u0434\u0443\u043b\u0438 \u0438\u0437 configSrc: %s' % ', '.join(result.keys()))
    else:
        print('\u041e\u0431\u0449\u0438\u0435 \u043c\u043e\u0434\u0443\u043b\u0438 \u0438\u0437 configSrc: \u043d\u0435 \u043f\u043e\u043d\u0430\u0434\u043e\u0431\u0438\u043b\u0438\u0441\u044c')
    return result


def write_common_module_stubs(cfg_dir, ns_decl, common_modules):
    # Пустые двойники с флагами контекста из выгрузки.
    if not common_modules:
        return
    cm_out = os.path.join(cfg_dir, 'CommonModules')
    os.makedirs(cm_out, exist_ok=True)
    for name, flags in common_modules.items():
        flag_xml = ''.join('\n\t\t\t<%s>%s</%s>' % (fl, flags[fl], fl) for fl in COMMON_MODULE_FLAGS)
        cm_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {ns_decl}>
\t<CommonModule uuid="{new_uuid()}">
\t\t<Properties>
\t\t\t<Name>{name}</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>{flag_xml}
\t\t\t<ReturnValuesReuse>DontUse</ReturnValuesReuse>
\t\t</Properties>
\t</CommonModule>
</MetaDataObject>
"""
        write_bom(os.path.join(cm_out, name + '.xml'), cm_xml)
        ext_dir = os.path.join(cm_out, name, 'Ext')
        os.makedirs(ext_dir, exist_ok=True)
        write_bom(os.path.join(ext_dir, 'Module.bsl'), '')


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

    parser = argparse.ArgumentParser(description='Create temp 1C infobase with metadata stubs')
    parser.add_argument('-SourceDir', required=True)
    parser.add_argument('-V8Path', required=True)
    parser.add_argument('-TempBasePath', default='')
    # XML проверяемой обработки/отчёта: объект кладётся в конфигурацию-заглушку, чтобы платформа
    # смогла проверить его штатными проверками. Без параметра стаб работает как раньше.
    parser.add_argument('-EmbedSourceFile', default='')
    # Выгрузка целевой конфигурации: общие модули, к которым обращается код, получают в заглушке
    # пустых двойников с настоящими флагами контекста.
    parser.add_argument('-ConfigSrc', default='')
    parser.add_argument('-AdditionalV8Arguments', nargs='*', default=[],
                        help='Extra 1cv8 arguments, e.g. /UseHwLicenses+')
    parser.add_argument('-AdditionalIbcmdArguments', nargs='*', default=[],
                        help='Extra ibcmd arguments in --key=value form')
    known_opts = {s.lower() for a in parser._actions for s in a.option_strings}
    argv, v8_extra, ibcmd_extra = extract_extra_args(sys.argv[1:], known_opts)
    args = parser.parse_args(argv)

    args.SourceDir = clean_path(args.SourceDir, "-SourceDir")
    args.V8Path = clean_path(args.V8Path, "-V8Path")
    args.TempBasePath = clean_path(args.TempBasePath, "-TempBasePath")
    args.EmbedSourceFile = clean_path(args.EmbedSourceFile, "-EmbedSourceFile")
    args.ConfigSrc = clean_path(args.ConfigSrc, "-ConfigSrc")

    type_map = scan_ref_types(args.SourceDir)
    register_columns = scan_register_columns(args.SourceDir)
    object_children = resolve_object_children(scan_object_paths(args.SourceDir, type_map, register_columns), type_map)
    # Бизнес-процесс без задачи платформа не загружает
    if type_map.get('BusinessProcess'):
        type_map.setdefault('Task', {})[STUB_TASK_NAME] = True
    common_modules = scan_common_modules(args.SourceDir, args.ConfigSrc)
    has_ref_types = len(type_map) > 0
    embed_requested = bool(args.EmbedSourceFile and args.EmbedSourceFile.strip())
    need_cfg = has_ref_types or embed_requested or len(common_modules) > 0
    stub_format_version = detect_stub_format_version(args.SourceDir)
    stub_compat = stub_compatibility_mode(stub_format_version)
    ns_decl = f'{NS} version="{stub_format_version}"'

    temp_base = args.TempBasePath or os.path.join(tempfile.gettempdir(), f'epf_stub_db_{random.randint(0,999999)}')

    # Add registrator stub document if needed
    registrator_types = ['AccumulationRegister', 'AccountingRegister', 'CalculationRegister']
    needs_registrator = any(rt in type_map and len(type_map[rt]) > 0 for rt in registrator_types)
    if needs_registrator:
        type_map.setdefault('Document', {})['\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u0430'] = True  # ЗаглушкаРегистратора

    if need_cfg:
        cfg_dir = os.path.join(temp_base, 'cfg')
        os.makedirs(cfg_dir, exist_ok=True)

        embedded = None
        if embed_requested:
            embedded = add_source_object_to_config(args.EmbedSourceFile, cfg_dir)
            if not embedded:
                print('Error: %s is neither ExternalDataProcessor nor ExternalReport' % args.EmbedSourceFile,
                      file=sys.stderr)
                sys.exit(1)

        # Configuration.xml
        uuid_cfg = new_uuid()
        uuid_lang = new_uuid()
        co_ids = [new_uuid() for _ in range(7)]

        co_xml = ''
        for i in range(7):
            co_xml += f'\n\t\t\t<xr:ContainedObject>\n\t\t\t\t<xr:ClassId>{CLASS_IDS[i]}</xr:ClassId>\n\t\t\t\t<xr:ObjectId>{co_ids[i]}</xr:ObjectId>\n\t\t\t</xr:ContainedObject>'

        child_xml = '\n\t\t\t<Language>\u0420\u0443\u0441\u0441\u043a\u0438\u0439</Language>'  # Русский
        for cm_name in common_modules:
            child_xml += '\n\t\t\t<CommonModule>%s</CommonModule>' % cm_name
        for meta_type, names in type_map.items():
            if meta_type not in META_INFO:
                continue
            tag = META_INFO[meta_type][0]
            for name in names:
                child_xml += f'\n\t\t\t<{tag}>{name}</{tag}>'
        if embedded:
            child_xml += '\n\t\t\t<%s>%s</%s>' % (embedded['tag'], embedded['name'], embedded['tag'])

        cfg_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {ns_decl}>
\t<Configuration uuid="{uuid_cfg}">
\t\t<InternalInfo>{co_xml}
\t\t</InternalInfo>
\t\t<Properties>
\t\t\t<Name>StubConfig</Name>
\t\t\t<Synonym/>
\t\t\t<Comment/>
\t\t\t<NamePrefix/>
\t\t\t<ConfigurationExtensionCompatibilityMode>{stub_compat}</ConfigurationExtensionCompatibilityMode>
\t\t\t<DefaultRunMode>ManagedApplication</DefaultRunMode>
\t\t\t<UsePurposes>
\t\t\t\t<v8:Value xsi:type="app:ApplicationUsePurpose">PlatformApplication</v8:Value>
\t\t\t</UsePurposes>
\t\t\t<ScriptVariant>Russian</ScriptVariant>
\t\t\t<DefaultRoles/>
\t\t\t<Vendor/>
\t\t\t<Version/>
\t\t\t<UpdateCatalogAddress/>
\t\t\t<IncludeHelpInContents>false</IncludeHelpInContents>
\t\t\t<UseManagedFormInOrdinaryApplication>false</UseManagedFormInOrdinaryApplication>
\t\t\t<UseOrdinaryFormInManagedApplication>false</UseOrdinaryFormInManagedApplication>
\t\t\t<AdditionalFullTextSearchDictionaries/>
\t\t\t<CommonSettingsStorage/>
\t\t\t<ReportsUserSettingsStorage/>
\t\t\t<ReportsVariantsStorage/>
\t\t\t<FormDataSettingsStorage/>
\t\t\t<DynamicListsUserSettingsStorage/>
\t\t\t<URLExternalDataStorage/>
\t\t\t<Content/>
\t\t\t<DefaultReportForm/>
\t\t\t<DefaultReportVariantForm/>
\t\t\t<DefaultReportSettingsForm/>
\t\t\t<DefaultReportAppearanceTemplate/>
\t\t\t<DefaultDynamicListSettingsForm/>
\t\t\t<DefaultSearchForm/>
\t\t\t<DefaultDataHistoryChangeHistoryForm/>
\t\t\t<DefaultDataHistoryVersionDataForm/>
\t\t\t<DefaultDataHistoryVersionDifferencesForm/>
\t\t\t<DefaultCollaborationSystemUsersChoiceForm/>
\t\t\t<RequiredMobileApplicationPermissions/>
\t\t\t<UsedMobileApplicationFunctionalities/>
\t\t\t<StandaloneConfigurationRestrictionRoles/>
\t\t\t<MobileApplicationURLs/>
\t\t\t<AllowedIncomingShareRequestTypes/>
\t\t\t<MainClientApplicationWindowMode>Normal</MainClientApplicationWindowMode>
\t\t\t<DefaultInterface/>
\t\t\t<DefaultStyle/>
\t\t\t<DefaultLanguage>Language.\u0420\u0443\u0441\u0441\u043a\u0438\u0439</DefaultLanguage>
\t\t\t<BriefInformation/>
\t\t\t<DetailedInformation/>
\t\t\t<Copyright/>
\t\t\t<VendorInformationAddress/>
\t\t\t<ConfigurationInformationAddress/>
\t\t\t<DataLockControlMode>Managed</DataLockControlMode>
\t\t\t<ObjectAutonumerationMode>NotAutoFree</ObjectAutonumerationMode>
\t\t\t<ModalityUseMode>DontUse</ModalityUseMode>
\t\t\t<SynchronousPlatformExtensionAndAddInCallUseMode>DontUse</SynchronousPlatformExtensionAndAddInCallUseMode>
\t\t\t<InterfaceCompatibilityMode>Taxi</InterfaceCompatibilityMode>
\t\t\t<DatabaseTablespacesUseMode>DontUse</DatabaseTablespacesUseMode>
\t\t\t<CompatibilityMode>{stub_compat}</CompatibilityMode>
\t\t\t<DefaultConstantsForm/>
\t\t</Properties>
\t\t<ChildObjects>{child_xml}
\t\t</ChildObjects>
\t</Configuration>
</MetaDataObject>
"""
        write_bom(os.path.join(cfg_dir, 'Configuration.xml'), cfg_xml)

        # Language
        lang_dir = os.path.join(cfg_dir, 'Languages')
        os.makedirs(lang_dir, exist_ok=True)
        lang_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {ns_decl}>
\t<Language uuid="{uuid_lang}">
\t\t<Properties>
\t\t\t<Name>\u0420\u0443\u0441\u0441\u043a\u0438\u0439</Name>
\t\t\t<Synonym>
\t\t\t\t<v8:item>
\t\t\t\t\t<v8:lang>ru</v8:lang>
\t\t\t\t\t<v8:content>\u0420\u0443\u0441\u0441\u043a\u0438\u0439</v8:content>
\t\t\t\t</v8:item>
\t\t\t</Synonym>
\t\t\t<Comment/>
\t\t\t<LanguageCode>ru</LanguageCode>
\t\t</Properties>
\t</Language>
</MetaDataObject>
"""
        write_bom(os.path.join(lang_dir, '\u0420\u0443\u0441\u0441\u043a\u0438\u0439.xml'), lang_xml)

        write_common_module_stubs(cfg_dir, ns_decl, common_modules)

        # Metadata stubs
        for meta_type, names in type_map.items():
            if meta_type not in META_INFO:
                continue
            tag, dirname = META_INFO[meta_type]
            obj_dir = os.path.join(cfg_dir, dirname)
            os.makedirs(obj_dir, exist_ok=True)

            for obj_name in names:
                obj_uuid = new_uuid()
                internal_xml = build_internal_info(meta_type, obj_name)
                if internal_xml:
                    internal_xml = '\n' + internal_xml

                sa = build_std_attrs(meta_type)

                if meta_type == 'Document':
                    rr_xml = '<RegisterRecords/>'
                    if obj_name == '\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u0430':  # ЗаглушкаРегистратора
                        rr_lines = []
                        for rt in registrator_types:
                            if rt in type_map:
                                for rn in type_map[rt]:
                                    rr_lines.append(f'\t\t\t\t<xr:Item xsi:type="xr:MDObjectRef">{rt}.{rn}</xr:Item>')
                        if rr_lines:
                            rr_xml = '<RegisterRecords>\n' + '\n'.join(rr_lines) + '\n\t\t\t</RegisterRecords>'
                    props_xml = build_doc_props(obj_name, sa, rr_xml)
                elif meta_type in PROPS:
                    props_xml = PROPS[meta_type](obj_name, sa)
                else:
                    props_xml = f'\t\t\t<Name>{obj_name}</Name>\n\t\t\t<Synonym/>\n\t\t\t<Comment/>'

                # ChildObjects — varies by type
                if meta_type == 'DefinedType':
                    child_obj_xml = ''
                elif meta_type == 'InformationRegister':
                    reg_key = f'InformationRegister.{obj_name}'
                    cols = list(register_columns.get(reg_key, {}).keys()) or ['\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430']
                    parts = []
                    for i, col in enumerate(cols):
                        u = new_uuid()
                        if i == 0:
                            parts.append(f"""\t\t\t<Dimension uuid="{u}">
\t\t\t\t<Properties>
\t\t\t\t\t<Name>{col}</Name>
\t\t\t\t\t<Synonym/><Comment/>
\t\t\t\t\t<Type><v8:Type>xs:string</v8:Type><v8:StringQualifiers><v8:Length>10</v8:Length><v8:AllowedLength>Variable</v8:AllowedLength></v8:StringQualifiers></Type>
\t\t\t\t\t<PasswordMode>false</PasswordMode><Format/><EditFormat/><ToolTip/><MarkNegatives>false</MarkNegatives><Mask/>
\t\t\t\t\t<MultiLine>false</MultiLine><ExtendedEdit>false</ExtendedEdit>
\t\t\t\t\t<MinValue xsi:nil="true"/><MaxValue xsi:nil="true"/>
\t\t\t\t\t<FillFromFillingValue>false</FillFromFillingValue><FillValue xsi:nil="true"/><FillChecking>DontCheck</FillChecking>
\t\t\t\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems><ChoiceParameterLinks/><ChoiceParameters/>
\t\t\t\t\t<QuickChoice>Auto</QuickChoice><CreateOnInput>Auto</CreateOnInput><ChoiceForm/><LinkByType/><ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t\t\t<Master>false</Master><MainFilter>true</MainFilter><DenyIncompleteValues>false</DenyIncompleteValues>
\t\t\t\t\t<Indexing>DontIndex</Indexing><FullTextSearch>Use</FullTextSearch><DataHistory>Use</DataHistory>
\t\t\t\t</Properties>
\t\t\t</Dimension>""")
                        else:
                            parts.append(f"""\t\t\t<Attribute uuid="{u}">
\t\t\t\t<Properties>
\t\t\t\t\t<Name>{col}</Name>
\t\t\t\t\t<Synonym/><Comment/>
\t\t\t\t\t<Type><v8:Type>xs:string</v8:Type><v8:StringQualifiers><v8:Length>10</v8:Length><v8:AllowedLength>Variable</v8:AllowedLength></v8:StringQualifiers></Type>
\t\t\t\t\t<PasswordMode>false</PasswordMode><Format/><EditFormat/><ToolTip/><MarkNegatives>false</MarkNegatives><Mask/>
\t\t\t\t\t<MultiLine>false</MultiLine><ExtendedEdit>false</ExtendedEdit>
\t\t\t\t\t<MinValue xsi:nil="true"/><MaxValue xsi:nil="true"/>
\t\t\t\t\t<FillFromFillingValue>false</FillFromFillingValue><FillValue xsi:nil="true"/><FillChecking>DontCheck</FillChecking>
\t\t\t\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems><ChoiceParameterLinks/><ChoiceParameters/>
\t\t\t\t\t<QuickChoice>Auto</QuickChoice><CreateOnInput>Auto</CreateOnInput><ChoiceForm/><LinkByType/><ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t\t\t<Indexing>DontIndex</Indexing><FullTextSearch>Use</FullTextSearch><DataHistory>Use</DataHistory>
\t\t\t\t</Properties>
\t\t\t</Attribute>""")
                    child_obj_xml = '\n\t\t<ChildObjects>\n' + '\n'.join(parts) + '\n\t\t</ChildObjects>'
                elif meta_type in ('AccumulationRegister', 'AccountingRegister', 'CalculationRegister'):
                    reg_key = f'{meta_type}.{obj_name}'
                    cols = list(register_columns.get(reg_key, {}).keys())
                    parts = []
                    # Required stub Resource
                    parts.append(f"""\t\t\t<Resource uuid="{new_uuid()}">
\t\t\t\t<Properties>
\t\t\t\t\t<Name>\u0417\u0430\u0433\u043b\u0443\u0448\u043a\u0430</Name>
\t\t\t\t\t<Synonym/><Comment/>
\t\t\t\t\t<Type><v8:Type>xs:decimal</v8:Type><v8:NumberQualifiers><v8:Digits>15</v8:Digits><v8:FractionDigits>2</v8:FractionDigits><v8:AllowedSign>Any</v8:AllowedSign></v8:NumberQualifiers></Type>
\t\t\t\t\t<PasswordMode>false</PasswordMode><Format/><EditFormat/><ToolTip/><MarkNegatives>false</MarkNegatives><Mask/>
\t\t\t\t\t<MultiLine>false</MultiLine><ExtendedEdit>false</ExtendedEdit>
\t\t\t\t\t<MinValue xsi:nil="true"/><MaxValue xsi:nil="true"/><FillChecking>DontCheck</FillChecking>
\t\t\t\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems><ChoiceParameterLinks/><ChoiceParameters/>
\t\t\t\t\t<QuickChoice>Auto</QuickChoice><CreateOnInput>Auto</CreateOnInput><ChoiceForm/><LinkByType/><ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t\t</Properties>
\t\t\t</Resource>""")
                    # Form-referenced columns as Dimensions
                    for col in cols:
                        parts.append(f"""\t\t\t<Dimension uuid="{new_uuid()}">
\t\t\t\t<Properties>
\t\t\t\t\t<Name>{col}</Name>
\t\t\t\t\t<Synonym/><Comment/>
\t\t\t\t\t<Type><v8:Type>xs:string</v8:Type><v8:StringQualifiers><v8:Length>10</v8:Length><v8:AllowedLength>Variable</v8:AllowedLength></v8:StringQualifiers></Type>
\t\t\t\t\t<PasswordMode>false</PasswordMode><Format/><EditFormat/><ToolTip/><MarkNegatives>false</MarkNegatives><Mask/>
\t\t\t\t\t<MultiLine>false</MultiLine><ExtendedEdit>false</ExtendedEdit>
\t\t\t\t\t<MinValue xsi:nil="true"/><MaxValue xsi:nil="true"/><FillChecking>DontCheck</FillChecking>
\t\t\t\t\t<ChoiceFoldersAndItems>Items</ChoiceFoldersAndItems><ChoiceParameterLinks/><ChoiceParameters/>
\t\t\t\t\t<QuickChoice>Auto</QuickChoice><CreateOnInput>Auto</CreateOnInput><ChoiceForm/><LinkByType/><ChoiceHistoryOnInput>Auto</ChoiceHistoryOnInput>
\t\t\t\t\t<FullTextSearch>Use</FullTextSearch>
\t\t\t\t</Properties>
\t\t\t</Dimension>""")
                    child_obj_xml = '\n\t\t<ChildObjects>\n' + '\n'.join(parts) + '\n\t\t</ChildObjects>'
                else:
                    child_obj_xml = '\n\t\t<ChildObjects/>'

                ci = object_children.get(f'{meta_type}.{obj_name}')
                if ci:
                    if ci['hierarchical']:
                        props_xml = props_xml.replace('<Hierarchical>false<', '<Hierarchical>true<')
                    if ci['owner']:
                        props_xml = props_xml.replace('<Owners/>', f'<Owners><xr:Item xsi:type="xr:MDObjectRef">Catalog.{ci["owner"]}</xr:Item></Owners>')
                    child_parts = [build_stub_attribute(n, ty, False) for n, ty in ci['attrs'].values()]
                    child_parts += [build_stub_tabular_section(meta_type, obj_name, n, cols) for n, cols in ci['tabular'].values()]
                    if child_parts:
                        child_obj_xml = '\n\t\t<ChildObjects>\n' + '\n'.join(child_parts) + '\n\t\t</ChildObjects>'

                obj_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {ns_decl}>
\t<{tag} uuid="{obj_uuid}">{internal_xml}
\t\t<Properties>
{props_xml}
\t\t</Properties>{child_obj_xml}
\t</{tag}>
</MetaDataObject>
"""
                write_bom(os.path.join(obj_dir, f'{obj_name}.xml'), obj_xml)

        print(f'Generated stub configuration with {len(type_map)} metadata types')
        if register_columns:
            print('WARNING: Register column categories (Dimension/Resource/Attribute) are guessed. Form field bindings may not survive round-trip through a real database.')

    # Stub via ibcmd (one call: create [--import --apply])
    stub_engine = "ibcmd" if os.path.basename(args.V8Path).lower().startswith("ibcmd") else "1cv8"

    # --- Resolve additional arguments for the selected engine ---
    arg_hints = {"/F": "-TempBasePath", "--db-path": "-TempBasePath"}
    extra_args = resolve_extra_args(stub_engine, v8_extra, ibcmd_extra, arg_hints)
    if stub_engine == "ibcmd":
        import shutil
        print(f'Creating infobase (ibcmd): {temp_base}')
        ib_data = tempfile.mkdtemp(prefix="stub_data_")
        ib_args = [args.V8Path, 'infobase', 'create', f'--db-path={temp_base}', '--create-database']
        if need_cfg:
            ib_args += [f'--import={os.path.join(temp_base, "cfg")}', '--apply', '--force']
        ib_args.append(f'--data={ib_data}')
        ib_args.extend(extra_args)
        result = run_ibcmd(ib_args, warn_no_user=False)
        shutil.rmtree(ib_data, ignore_errors=True)
        if result.returncode != 0:
            if result.stdout:
                print(result.stdout)
            if result.stderr:
                print(result.stderr, file=sys.stderr)
            print(f'Failed to create stub infobase (code: {result.returncode})', file=sys.stderr)
            sys.exit(1)
        if need_cfg:
            import shutil
            shutil.rmtree(os.path.join(temp_base, 'cfg'), ignore_errors=True)
        print(f'[OK] Stub database created: {temp_base}')
        print(temp_base)
        sys.exit(0)

    # Create infobase
    print(f'Creating infobase: {temp_base}')
    result = run_v8(args.V8Path, ['CREATEINFOBASE', f'File="{temp_base}"', '/DisableStartupDialogs']
                    + [quote_if_needed(a) for a in extra_args])
    if result.returncode != 0:
        print_platform_output(result)
        print(f'Failed to create infobase (code: {result.returncode})', file=sys.stderr)
        sys.exit(1)

    if need_cfg:
        cfg_dir = os.path.join(temp_base, 'cfg')
        # LoadConfigFromFiles
        print('Loading configuration from files...')
        load_log = os.path.join(temp_base, 'load_log.txt')
        result = run_v8(args.V8Path, ['DESIGNER', f'/F"{temp_base}"', '/LoadConfigFromFiles', f'"{cfg_dir}"',
                                      '/Out', f'"{load_log}"',
                                      '/DisableStartupDialogs'] + [quote_if_needed(a) for a in extra_args])
        if result.returncode != 0:
            # Причина отказа живёт только в /Out: в консоль пакетный 1cv8 не пишет ничего.
            if os.path.isfile(load_log):
                try:
                    with io.open(load_log, encoding='utf-8-sig', errors='replace') as fh:
                        text = fh.read().strip()
                    if text:
                        print(text)
                except Exception:
                    pass
            print_platform_output(result)
            print(f'Failed to load config (code: {result.returncode})', file=sys.stderr)
            sys.exit(1)

        # UpdateDBCfg
        print('Updating database configuration...')
        update_log = os.path.join(temp_base, 'update_log.txt')
        result = run_v8(args.V8Path, ['DESIGNER', f'/F"{temp_base}"', '/UpdateDBCfg', '/Out', f'"{update_log}"',
                                      '/DisableStartupDialogs'] + [quote_if_needed(a) for a in extra_args])
        if result.returncode != 0:
            if os.path.isfile(update_log):
                try:
                    with open(update_log, 'r', encoding='utf-8-sig') as f:
                        print(f.read())
                except Exception:
                    pass
            print_platform_output(result)
            print(f'Failed to update DB config (code: {result.returncode})', file=sys.stderr)
            sys.exit(1)

        # Cleanup cfg dir
        import shutil
        shutil.rmtree(cfg_dir, ignore_errors=True)

    print(f'[OK] Stub database created: {temp_base}')
    print(temp_base)


if __name__ == '__main__':
    main()
