#!/usr/bin/env python3
# epf-build v1.36 — Build external data processor or report (EPF/ERF) from XML sources
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import atexit
import glob
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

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



# --- Запись базы в .v8-project.json ---
# Модель не передаёт ни путь к платформе конкретной базы, ни реквизиты хранилища: скрипт
# сопоставляет параметры соединения с записью в databases[] и берёт их оттуда. Тот же приём,
# что в cf-edit.py (сопоставление по configSrc).
def same_path(a, b):
    if not a or not b:
        return False
    try:
        return os.path.abspath(a).rstrip("\\/").lower() == os.path.abspath(b).rstrip("\\/").lower()
    except Exception:
        return False


def resolve_infobase_path(path):
    """Относительный путь к базе — от корня проекта (каталог .v8-project.json, вверх от рабочего
    каталога), как configSrc; без файла проекта — от рабочего каталога. Платформе уходит только
    абсолютный: ibcmd считает относительный --db-path от каталога --data, а он у навыков временный."""
    if not path:
        return path
    # Абсолютный на Windows — только с диском и разделителем или UNC, как в PS-порте; «\\x» берёт
    # диск базового каталога (os.path.join); «C:x» отклоняет ещё clean_path. На POSIX — os.path.isabs.
    absolute = re.match(r"^([A-Za-z]:[\\/]|[\\/]{2})", path) if os.name == "nt" else os.path.isabs(path)
    if not absolute:
        cwd = os.getcwd()
        base = cwd
        d = cwd
        for _ in range(20):
            if not d:
                break
            if os.path.isfile(os.path.join(d, ".v8-project.json")):
                base = d
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        path = os.path.abspath(os.path.join(base, path))
    # Хвостовые разделители срезаются, но корень («C:\\», на POSIX «/») остаётся корнем
    seps, keep = ("\\/", 3) if os.name == "nt" else ("/", 1)
    while len(path) > keep and path[-1] in seps:
        path = path[:-1]
    return path


def resolve_work_path(path):
    """Путь файла или каталога — от рабочего каталога. Платформе уходит только абсолютный: ibcmd
    отбрасывает ведущие «..» относительного пути и читает или пишет не там."""
    if not path:
        return path
    # Абсолютный — как в resolve_infobase_path.
    absolute = re.match(r"^([A-Za-z]:[\\/]|[\\/]{2})", path) if os.name == "nt" else os.path.isabs(path)
    if not absolute:
        path = os.path.abspath(os.path.join(os.getcwd(), path))
    seps, keep = ("\\/", 3) if os.name == "nt" else ("/", 1)
    while len(path) > keep and path[-1] in seps:
        path = path[:-1]
    return path


def find_project_database(args):
    """Запись базы в реестре, соответствующая переданному соединению. None, если не найдена."""
    pf = _sg_find_v8project(os.getcwd())
    if not pf:
        return None
    try:
        with open(pf, encoding="utf-8-sig") as f:
            proj = json.load(f)
    except Exception:
        return None
    for db in proj.get("databases") or []:
        if args.InfoBasePath and db.get("path") and same_path(os.path.join(os.path.dirname(pf), db["path"]), args.InfoBasePath):
            return db
        if args.InfoBaseServer and args.InfoBaseRef and db.get("server") and db.get("ref"):
            if (db["server"].lower() == args.InfoBaseServer.lower()
                    and db["ref"].lower() == args.InfoBaseRef.lower()):
                return db
    return None


def _find_project_v8path(args):
    """Walk up from CWD to find .v8-project.json and read its v8path.

    v8path записи базы сильнее корневого: в одном проекте базы живут на разных версиях
    платформы, а версию формата выгрузки задаёт та платформа, которая выгружает.
    """
    db = find_project_database(args)
    if db and db.get("v8path"):
        return db["v8path"]
    d = os.getcwd()
    while True:
        pf = os.path.join(d, ".v8-project.json")
        if os.path.isfile(pf):
            try:
                with open(pf, encoding="utf-8-sig") as f:
                    data = json.load(f)
                v = data.get("v8path")
                if v:
                    return v
            except Exception:
                pass
            return None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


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


def _version_dir(p):
    """Version dir for both Windows (.../1cv8/<ver>/bin/1cv8.exe) and *nix (.../1cv8/<ver>/1cv8)."""
    parent = os.path.dirname(p)
    if os.path.basename(parent).lower() == "bin":
        parent = os.path.dirname(parent)
    return os.path.basename(parent)


def _version_key(p):
    """Numeric sort key from version dir name."""
    return [int(x) for x in re.findall(r"\d+", _version_dir(p))]


def resolve_v8path(v8path, args):
    """Resolve path to a 1C executable (1cv8; ibcmd only when given explicitly)."""
    if not v8path:
        v8path = _find_project_v8path(args)
    if not v8path:
        if os.name == "nt":
            candidates = (
                glob.glob(r"C:\Program Files\1cv8\*\bin\1cv8.exe")
                + glob.glob(r"C:\Program Files (x86)\1cv8\*\bin\1cv8.exe")
            )
        else:
            # PY-only: PS-порт на *nix не исполняется, поэтому *nix-раскладки нет в .ps1.
            candidates = glob.glob("/opt/1cv8/*/1cv8")
        if candidates:
            v8path = max(candidates, key=_version_key)
            print(f"Auto-selected platform {_version_dir(v8path)}: {v8path}")
        else:
            print("Error: 1C executable not found. Specify -V8Path")
            sys.exit(1)
    if os.path.isdir(v8path):
        # PY-only: на *nix исполняемый называется "1cv8" (без .exe); ibcmd — только явным путём.
        exe = "1cv8.exe" if os.name == "nt" else "1cv8"
        v8path = os.path.join(v8path, exe)
    if not os.path.isfile(v8path):
        print(f"Error: 1C executable not found at {v8path}")
        sys.exit(1)
    return v8path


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


def assert_infobase_exists(path):
    """These skills work on a ready infobase. Saying so up front beats the platform's
    "Неверные или отсутствующие параметры соединения" after a launch."""
    if not path:
        return
    if not os.path.isfile(os.path.join(path, "1Cv8.1CD")):
        print(f"Error: information base not found at {path} (no 1Cv8.1CD)")
        sys.exit(1)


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


def quote_text(value):
    """Free text (user, password, comment, label, list name) framed in quotes for the 1cv8
    command line. A lone quote inside the value ends it, and the rest is dropped silently
    (замер 2026-11-14: «-comment» хранилища сохраняется до кавычки, exit 0); 1C reads a
    doubled quote as one, «\\"» не понимает. On POSIX too: 1cv8 parses quotes inside each
    argv element the same way (замер на darwin, 8.3.27), so the quote is doubled on every OS;
    there run_v8 strips only the framing pair and leaves the doubled quote inside."""
    value = str(value)    # a registry value may be a JSON number
    return '"%s"' % value.replace('"', '""')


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


def output_nonempty(path):
    """Postcondition: the platform must have produced a non-empty output file.
    Exit code 0 without it (broken/headless env) is a false success — reject it."""
    return os.path.isfile(path) and os.path.getsize(path) > 0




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


# --- Проверка исходников платформой ---
# Сборка .epf/.erf ничего не проверяет: /LoadExternalDataProcessorOrReportFromFiles упаковывает XML
# и модули не компилирует, поэтому сломанный модуль доезжает до пользователя и падает при открытии
# обработки. Прямой команды «проверь внешнюю обработку» у платформы нет, но объект КОНФИГУРАЦИИ она
# проверяет — поэтому обработка кладётся в конфигурацию временной базы (stub-db-create
# -EmbedSourceFile) и спрашивается штатной /CheckConfig.
#
# Запуск отдельный и только через 1cv8: у ibcmd такой команды нет, а в одной командной строке
# DESIGNER выполняет лишь последнюю пакетную команду.
def get_check_flags(checks, contexts):
    flags = []
    if 'modules' in checks:
        for c in contexts:
            flags.append('-' + c)
    if 'handlers' in checks:
        flags.append('-HandlersExistence')
    if 'unreferenced' in checks:
        flags.append('-UnreferenceProcedures')
    if 'empty-handlers' in checks:
        flags.append('-EmptyHandlers')
    if 'config' in checks:
        flags += ['-ConfigLogIntegrity', '-IncorrectReferences']
    return flags


# Платформа называет объект своим именем внутри конфигурации; модели нужен путь к исходнику.
# Путь СКЛЕИВАЕТСЯ по конвенции выгрузки, поэтому возвращается только существующий файл:
# выдуманный путь хуже отсутствующего — модель пойдёт открывать файл, которого нет.
def resolve_source_path(line, source_dir):
    candidate = None
    m = re.search(r'(?:\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430|\u041e\u0442\u0447\u0435\u0442|DataProcessor|Report)\.([^.]+)\.(?:\u0424\u043e\u0440\u043c\u0430|Form)\.([^.]+)\.', line)
    if m:
        candidate = os.path.join(source_dir, m.group(1), 'Forms', m.group(2), 'Ext', 'Form', 'Module.bsl')
    if candidate is None:
        m = re.search(r'(?:\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430|\u041e\u0442\u0447\u0435\u0442|DataProcessor|Report)\.([^.]+)\.(?:\u041c\u043e\u0434\u0443\u043b\u044c\u041e\u0431\u044a\u0435\u043a\u0442\u0430|ObjectModule)', line)
        if m:
            candidate = os.path.join(source_dir, m.group(1), 'Ext', 'ObjectModule.bsl')
    if candidate is None:
        m = re.search(r'(?:\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430|\u041e\u0442\u0447\u0435\u0442|DataProcessor|Report)\.([^.]+)\.(?:\u041c\u043e\u0434\u0443\u043b\u044c\u041c\u0435\u043d\u0435\u0434\u0436\u0435\u0440\u0430|ManagerModule)', line)
        if m:
            candidate = os.path.join(source_dir, m.group(1), 'Ext', 'ManagerModule.bsl')
    if candidate and os.path.isfile(candidate):
        return candidate
    return None


# True, если платформа нашла проблемы — вызывающий не собирает артефакт.
def invoke_source_check(exe, base_path, flags, source_dir, extra_args, config_src=None):
    exe_dir = os.path.dirname(exe)
    exe_leaf = os.path.basename(exe)
    if exe_leaf.lower().startswith('ibcmd'):
        v8 = os.path.join(exe_dir, '1cv8' + os.path.splitext(exe)[1])
    else:
        v8 = exe
    if not os.path.exists(v8):
        print(f'[note] source check skipped: 1cv8 not found at {v8}')
        return False
    d = os.path.join(tempfile.gettempdir(), f'epf_check_{random.randint(0, 999999)}')
    os.makedirs(d, exist_ok=True)
    try:
        out_file = os.path.join(d, 'check_log.txt')
        a = (['DESIGNER', '/F', f'"{base_path}"', '/CheckConfig'] + flags
             + ['/Out', f'"{out_file}"', '/DisableStartupDialogs']
             + [quote_if_needed(x) for x in extra_args])
        print(f"Running: 1cv8.exe {' '.join(format_args_for_display(a, '1cv8'))}")
        result = run_v8(v8, a)
        lines = []
        if os.path.isfile(out_file):
            try:
                with io.open(out_file, encoding='utf-8-sig', errors='replace') as fh:
                    raw = fh.read()
                lines = [l for l in raw.splitlines() if l.strip()]
            except Exception:
                lines = []
        # Платформа отвечает 101 на найденные проблемы; «Ошибок не обнаружено» приходит с кодом 0.
        if result.returncode == 0:
            return False
        print('Error: \u043f\u043b\u0430\u0442\u0444\u043e\u0440\u043c\u0430 \u043d\u0430\u0448\u043b\u0430 \u043f\u0440\u043e\u0431\u043b\u0435\u043c\u044b \u0432 \u0438\u0441\u0445\u043e\u0434\u043d\u0438\u043a\u0430\u0445 \u2014 \u0441\u0431\u043e\u0440\u043a\u0430 \u043e\u0442\u043c\u0435\u043d\u0435\u043d\u0430')
        # Пустой лог при ненулевом коде — отказ не по находкам (база занята, нет лицензии); молчать нельзя.
        if not lines:
            print(f'  платформа вернула код {result.returncode} без сообщений')
        hinted = []
        for i, l in enumerate(lines):
            print(f'  {l.rstrip()}')
            src_path = resolve_source_path(l, source_dir)
            if src_path:
                print(f'    -> {src_path}')
            # Подсказка — под строкой кода, которую платформа печатает следом за ошибкой.
            hint = get_undefined_module_hint(lines[i - 1], l, hinted, config_src) if i > 0 else None
            if hint:
                print(f'    [hint] {hint}')
        if hinted and not config_src:
            print('[hint] \u041e\u0431\u0449\u0438\u0435 \u043c\u043e\u0434\u0443\u043b\u0438 \u043a\u043e\u043d\u0444\u0438\u0433\u0443\u0440\u0430\u0446\u0438\u0438 \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0435 \u043d\u0435 \u0432\u0438\u0434\u043d\u044b: %s.' % ', '.join(hinted))
            print('       \u0423\u043a\u0430\u0436\u0438\u0442\u0435 -ConfigSrc (\u043a\u0430\u0442\u0430\u043b\u043e\u0433 \u0432\u044b\u0433\u0440\u0443\u0437\u043a\u0438 \u043a\u043e\u043d\u0444\u0438\u0433\u0443\u0440\u0430\u0446\u0438\u0438) \u0438\u043b\u0438 \u0431\u0430\u0437\u0443 \u0441 configSrc \u0432 .v8-project.json; \u043b\u0438\u0431\u043e \u0441\u043e\u0431\u0435\u0440\u0438\u0442\u0435 \u0431\u0435\u0437 \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0438: -Checks off')
        return True
    finally:
        shutil.rmtree(d, ignore_errors=True)


# Выгрузка целевой конфигурации для проверки: явный -ConfigSrc, иначе configSrc базы из реестра.
# Без неё обращения к общим модулям конфигурации проверка считает неопределёнными переменными.
def resolve_config_src(args):
    if args.ConfigSrc:
        if not os.path.isdir(args.ConfigSrc):
            print('Error: -ConfigSrc not found: %s' % args.ConfigSrc)
            sys.exit(1)
        return os.path.abspath(args.ConfigSrc)
    db = find_project_database(args)
    if not db or not db.get('configSrc'):
        return None
    p = str(db['configSrc'])
    # Реестр пишут и на Windows: относительный путь может прийти с обратными слешами.
    if os.sep == '/':
        p = p.replace('\\', '/')
    if not os.path.isabs(p):
        pf = _sg_find_v8project(os.getcwd())
        p = os.path.join(os.path.dirname(pf), p)
    if not os.path.isdir(p):
        print('WARNING: configSrc \u0431\u0430\u0437\u044b \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d: %s \u2014 \u043e\u0431\u0449\u0438\u0435 \u043c\u043e\u0434\u0443\u043b\u0438 \u043a\u043e\u043d\u0444\u0438\u0433\u0443\u0440\u0430\u0446\u0438\u0438 \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0435 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u044b' % p)
        return None
    return p


# «Переменная не определена (X)» при обращении X.… — чаще всего общий модуль конфигурации, которого
# проверке не показали. Платформа печатает строку кода следующей строкой лога с меткой <<?>> перед X.
# Подсказка одна на имя; сама ошибка остаётся ошибкой.
def get_undefined_module_hint(line, code_line, hinted, config_src):
    m = re.search(r'\u041f\u0435\u0440\u0435\u043c\u0435\u043d\u043d\u0430\u044f \u043d\u0435 \u043e\u043f\u0440\u0435\u0434\u0435\u043b\u0435\u043d\u0430 \(([^)]+)\)', line)
    if not m:
        return None
    name = m.group(1)
    if not re.search(r'<<\?>>\s*' + re.escape(name) + r'\s*\.', code_line):
        return None
    if any(h.casefold() == name.casefold() for h in hinted):
        return None
    hinted.append(name)
    if not config_src:
        return '\u043f\u043e\u0445\u043e\u0436\u0435 \u043d\u0430 \u043e\u0431\u0449\u0438\u0439 \u043c\u043e\u0434\u0443\u043b\u044c \u043a\u043e\u043d\u0444\u0438\u0433\u0443\u0440\u0430\u0446\u0438\u0438 \u2014 \u0432\u044b\u0433\u0440\u0443\u0437\u043a\u0430 \u043a\u043e\u043d\u0444\u0438\u0433\u0443\u0440\u0430\u0446\u0438\u0438 \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0435 \u043d\u0435 \u043f\u0435\u0440\u0435\u0434\u0430\u043d\u0430'
    cm_dir = os.path.join(config_src, 'CommonModules')
    in_cfg = os.path.isdir(cm_dir) and any(
        f.lower().endswith('.xml') and os.path.splitext(f)[0].casefold() == name.casefold()
        and os.path.isfile(os.path.join(cm_dir, f))
        for f in os.listdir(cm_dir))
    if in_cfg:
        return '\u043e\u0431\u0449\u0438\u0439 \u043c\u043e\u0434\u0443\u043b\u044c %s \u0435\u0441\u0442\u044c \u0432 configSrc, \u043d\u043e \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d \u0432 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u0435 \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0438 (\u0441\u043c. \u00ab\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430: \u2026\u00bb \u0432 \u0441\u0442\u0440\u043e\u043a\u0435 \u0432\u044b\u0448\u0435)' % name
    return '\u043e\u0431\u0449\u0435\u0433\u043e \u043c\u043e\u0434\u0443\u043b\u044f %s \u043d\u0435\u0442 \u0432 configSrc (%s)' % (name, config_src)


# Проверять ли исходники: -Checks off сильнее настройки проекта externalCheck.
def get_source_check_list(checks):
    known = ['modules', 'handlers', 'unreferenced', 'empty-handlers', 'config']
    if checks:
        lst = [c.strip().lower() for c in checks.split(',') if c.strip()]
        if 'off' in lst:
            return []
        for c in lst:
            if c not in known:
                print(f'Error: unknown check \'{c}\' (expected: {", ".join(known)} or off)')
                sys.exit(1)
        return lst
    pf = _sg_find_v8project(os.getcwd())
    if pf:
        try:
            with open(pf, encoding='utf-8-sig') as fh:
                proj = json.load(fh)
            if 'externalCheck' in proj and not proj['externalCheck']:
                return []
        except Exception:
            pass
    return ['modules', 'handlers']


def secure_command_line_enabled(args):
    """Project option: pass the 1cv8 command line through a /@ file so the password never
    reaches argv. databases[].secureCommandLine wins over the root key; only a JSON boolean
    is accepted — bool("false") would be True, so strings and numbers are rejected."""
    pf = _sg_find_v8project(os.getcwd())
    if not pf:
        return False
    try:
        with open(pf, encoding="utf-8-sig") as f:
            proj = json.load(f)
    except Exception as e:
        print("Error: cannot parse %s: %s" % (pf, e))
        sys.exit(1)
    db = find_project_database(args)
    if db is not None and "secureCommandLine" in db:
        v = db["secureCommandLine"]
        if isinstance(v, bool):
            return v
        print("Error: secureCommandLine in databases[] must be a JSON boolean (true/false), got: %r" % (v,))
        sys.exit(1)
    if "secureCommandLine" in proj:
        v = proj["secureCommandLine"]
        if isinstance(v, bool):
            return v
        print("Error: secureCommandLine in %s must be a JSON boolean (true/false), got: %r" % (pf, v))
        sys.exit(1)
    return False


def build_platform_launch(platform_path, arguments, engine, secure):
    """Launch plan: what to print, what to run, what to remove. Secure (1cv8 only): the whole
    command goes into a one-line /@ file in a private temp dir; otherwise the arguments run as
    is. The display is always a masked projection."""
    projection = " ".join(format_args_for_display(arguments, engine))
    if not secure:
        return {"arguments": arguments, "display": projection,
                "command_file": None, "projection": None}
    if engine != "1cv8":
        print("Error: secureCommandLine is supported for 1cv8 only (ibcmd has no parameter-file mode)")
        sys.exit(1)
    line = " ".join(arguments)
    if not line:
        print("Error: empty platform command")
        sys.exit(1)
    if "\r" in line or "\n" in line or "\0" in line:
        print("Error: the platform command contains a line break or NUL; a /@ file is one line. "
              "Disable secureCommandLine for this base.")
        sys.exit(1)
    # POSIX: only /tmp — the /@ path must be ASCII without spaces, otherwise the platform hangs.
    base_dir = "/tmp" if os.name != "nt" else None
    d = tempfile.mkdtemp(prefix="1c_secure_", dir=base_dir)
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME", "")
            # Только владелец: снимаем наследование, убираем SYSTEM, Администраторов и
            # OWNER RIGHTS (по SID — имена локализованы) и выдаём доступ владельцу.
            r = subprocess.run(["icacls", d, "/inheritance:r",
                                "/grant:r", user + ":F",
                                "/remove:g", "*S-1-5-18", "*S-1-5-32-544", "*S-1-3-4"],
                               capture_output=True)
            if r.returncode != 0:
                raise RuntimeError("icacls failed: " + r.stderr.decode("cp866", "replace").strip())
        elif not d.isascii() or " " in d:
            raise RuntimeError("the /@ path must be ASCII without spaces: %s" % d)
        file = os.path.join(d, "command.txt")
        enc = "mbcs" if os.name == "nt" else "utf-8"
        data = line.encode(enc)  # strict: a UnicodeEncodeError of the ANSI codepage is meaningful
        fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        with open(file, "rb") as f:
            if f.read().decode(enc) != line:
                raise RuntimeError("read-back differs from the command built")
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        hint = (" It is written in the system ANSI codepage on Windows, so a password, path "
                "or comment outside it cannot be used." if os.name == "nt" else "")
        print("Error: cannot prepare the /@ file: %s.%s Disable secureCommandLine for this base "
              "or change the value." % (e, hint))
        sys.exit(1)
    token = '/@"%s"' % file if os.name == "nt" else "/@%s" % file
    return {"arguments": [token], "display": token, "command_file": file,
            "projection": projection}


def remove_platform_launch(plan):
    if plan and plan.get("command_file"):
        shutil.rmtree(os.path.dirname(plan["command_file"]), ignore_errors=True)


# --- secret:// password references -----------------------------------------
# A password may be a reference resolved by the skill itself; only `env` and providers from the
# user's trusted config are resolved. Every other string is a literal password. The value never
# reaches stdout/stderr or an error message.
SECRET_PREFIX = "secret://"
SECRET_CONFIG_ENV = "CC_1C_SKILLS_SECRETS_CONFIG"
SECRET_CONFIG_VERSION = 1
SECRET_DEFAULT_TIMEOUT_MS = 10000
SECRET_MAX_STDOUT_BYTES = 1024 * 1024
SECRET_MAX_TIMEOUT_MS = 300000
SECRET_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class SecretError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def is_secret_ref(value):
    return isinstance(value, str) and value.startswith(SECRET_PREFIX)


def parse_secret_ref(value):
    """{provider, ref} for a syntactically valid reference, None otherwise."""
    if not is_secret_ref(value):
        return None
    rest = value[len(SECRET_PREFIX):]
    i = rest.find("/")
    if i <= 0:
        return None
    provider, ref = rest[:i], rest[i + 1:]
    if not SECRET_PROVIDER_RE.match(provider) or ref == "":
        return None
    return {"provider": provider, "ref": ref}


def _show_ref(value):
    s = re.sub(r"\s+", " ", str(value)).strip()
    return s[:197] + "..." if len(s) > 200 else s


def _normalize_timeout(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return SECRET_DEFAULT_TIMEOUT_MS
    return min(value, SECRET_MAX_TIMEOUT_MS)


def _secret_absolute_path(path):
    return isinstance(path, str) and path != "" and os.path.isabs(path)


def secret_config_path():
    """Path to the user-level provider config; the override must be absolute."""
    if SECRET_CONFIG_ENV in os.environ:
        value = os.environ.get(SECRET_CONFIG_ENV) or ""
        if not _secret_absolute_path(value):
            raise SecretError("%s must be an absolute path" % SECRET_CONFIG_ENV, "SECRET_CONFIG")
        return value
    if os.name == "nt":
        base = os.environ.get("APPDATA") or ""
        if not _secret_absolute_path(base):
            home = os.path.expanduser("~")
            if not home or home == "~":
                raise SecretError("cannot determine the user config directory; set %s"
                                  % SECRET_CONFIG_ENV, "SECRET_CONFIG")
            base = os.path.join(home, "AppData", "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or ""
        if not _secret_absolute_path(base):
            home = os.path.expanduser("~")
            if not home or home == "~":
                raise SecretError("cannot determine the user config directory; set %s"
                                  % SECRET_CONFIG_ENV, "SECRET_CONFIG")
            base = os.path.join(home, ".config")
    return os.path.join(base, "cc-1c-skills", "secrets.json")


def _validate_secret_provider(config_path, name, entry):
    if not SECRET_PROVIDER_RE.match(name):
        raise SecretError('%s: invalid provider name "%s"' % (config_path, name), "SECRET_CONFIG")
    if name == "env":
        raise SecretError('%s: provider name "env" is reserved' % config_path, "SECRET_CONFIG")
    if not isinstance(entry, dict):
        raise SecretError('%s: provider "%s" must be an object' % (config_path, name), "SECRET_CONFIG")
    for key in entry:
        if key not in ("command", "args", "timeoutMs"):
            raise SecretError('%s: provider "%s": unknown key "%s"' % (config_path, name, key),
                              "SECRET_CONFIG")
    command = entry.get("command")
    if not isinstance(command, str) or command.strip() == "":
        raise SecretError('%s: provider "%s": "command" must be a non-empty string'
                          % (config_path, name), "SECRET_CONFIG")
    args = entry.get("args")
    if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
        raise SecretError('%s: provider "%s": "args" must be an array of strings'
                          % (config_path, name), "SECRET_CONFIG")
    if not any("{ref}" in a for a in args):
        raise SecretError('%s: provider "%s": "args" must contain "{ref}"'
                          % (config_path, name), "SECRET_CONFIG")
    timeout_ms = None
    if "timeoutMs" in entry:
        timeout_ms = entry["timeoutMs"]
        if (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
                or timeout_ms <= 0 or timeout_ms > SECRET_MAX_TIMEOUT_MS):
            raise SecretError('%s: provider "%s": "timeoutMs" must be a positive integer <= %d'
                              % (config_path, name, SECRET_MAX_TIMEOUT_MS), "SECRET_CONFIG")
    return {"command": command.strip(), "args": list(args), "timeoutMs": timeout_ms}


def load_secret_providers(config_path):
    """{path, exists, providers}. A missing default file is normal; a missing override is not."""
    if not os.path.exists(config_path):
        return {"path": config_path, "exists": False, "providers": {}}
    try:
        with open(config_path, "rb") as f:
            raw_bytes = f.read()
    except FileNotFoundError:
        return {"path": config_path, "exists": False, "providers": {}}
    except OSError as e:
        raise SecretError("%s: cannot read the config (%s)" % (config_path, e), "SECRET_CONFIG")
    try:
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw = raw_bytes[3:].decode("utf-8")
        elif raw_bytes.startswith(b"\xff\xfe"):
            raw = raw_bytes[2:].decode("utf-16-le")
        elif raw_bytes.startswith(b"\xfe\xff"):
            raw = raw_bytes[2:].decode("utf-16-be")
        else:
            raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretError("%s: not valid JSON" % config_path, "SECRET_CONFIG")
    try:
        value = json.loads(raw)
    except Exception:
        # Never echo the parser text: it can quote a snippet of the file.
        raise SecretError("%s: not valid JSON" % config_path, "SECRET_CONFIG")
    if not isinstance(value, dict):
        raise SecretError("%s: the top level must be an object" % config_path, "SECRET_CONFIG")
    version = value.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != SECRET_CONFIG_VERSION:
        if "version" not in value:
            raise SecretError('%s: "version": %d is required (this is not a cc-1c-skills secrets config)'
                              % (config_path, SECRET_CONFIG_VERSION), "SECRET_CONFIG")
        raise SecretError('%s: unsupported "version": %s (expected %d)'
                          % (config_path, json.dumps(version), SECRET_CONFIG_VERSION), "SECRET_CONFIG")
    providers = {}
    for name, entry in value.items():
        if name == "version":
            continue
        providers[name] = _validate_secret_provider(config_path, name, entry)
    return {"path": config_path, "exists": True, "providers": providers}


def _kill_provider_tree(proc):
    if proc is None or proc.pid is None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def run_provider(provider, spec, ref, timeout_ms=None):
    """Run a provider; stdout is the value, stderr is discarded, the value never leaks."""
    ms = _normalize_timeout(timeout_ms if timeout_ms is not None else spec.get("timeoutMs"))
    args = [a.replace("{ref}", ref) for a in spec["args"]]
    label = "secret://%s/%s" % (provider, _show_ref(ref))
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "shell": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([spec["command"]] + args, **kwargs)
    except OSError as e:
        hint = ""
        if spec["command"].lower().endswith((".cmd", ".bat")):
            hint = " (a Windows .cmd/.bat shim needs an .exe or a Node adapter; shell is disabled)"
        raise SecretError('%s: cannot start provider "%s": %s%s' % (label, provider, e, hint),
                          "SECRET_SPAWN")

    state = {"size": 0, "overflow": False, "chunks": []}
    lock = threading.Lock()

    def reader():
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                with lock:
                    state["size"] += len(chunk)
                    if state["size"] > SECRET_MAX_STDOUT_BYTES:
                        state["overflow"] = True
                        _kill_provider_tree(proc)
                        break
                    state["chunks"].append(chunk)
        except OSError:
            pass

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    timed_out = False
    try:
        proc.wait(timeout=ms / 1000.0)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_provider_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    thread.join(timeout=1.0)
    reader_stuck = thread.is_alive()
    with lock:
        overflow = state["overflow"]
        data = b"".join(state["chunks"])
    if overflow:
        raise SecretError('%s: provider "%s" output exceeded %d bytes'
                          % (label, provider, SECRET_MAX_STDOUT_BYTES), "SECRET_TOO_LARGE")
    if timed_out:
        raise SecretError('%s: provider "%s" timed out after %d ms' % (label, provider, ms),
                          "SECRET_TIMEOUT")
    if reader_stuck:
        _kill_provider_tree(proc)
        raise SecretError('%s: provider "%s" did not finish writing stdout'
                          % (label, provider), "SECRET_EXIT")
    if proc.returncode is None:
        _kill_provider_tree(proc)
        raise SecretError('%s: provider "%s" did not exit' % (label, provider), "SECRET_EXIT")
    if proc.returncode != 0:
        if proc.returncode < 0:
            raise SecretError('%s: provider "%s" failed (signal %d)'
                              % (label, provider, -proc.returncode), "SECRET_EXIT")
        raise SecretError('%s: provider "%s" failed (exit %d)'
                          % (label, provider, proc.returncode), "SECRET_EXIT")
    value = data.decode("utf-8", errors="replace")
    if value.endswith("\r\n"):
        value = value[:-2]
    elif value.endswith("\n"):
        value = value[:-1]
    if value == "":
        raise SecretError('%s: provider "%s" returned an empty value' % (label, provider),
                          "SECRET_EMPTY")
    return value


def resolve_secret(value, timeout_ms=None):
    """Resolve a password. Anything that is not a registered reference is a literal."""
    if not is_secret_ref(value):
        return value
    parsed = parse_secret_ref(value)
    if not parsed:
        return value
    provider, ref = parsed["provider"], parsed["ref"]
    if provider == "env":
        if ref in os.environ:
            return os.environ[ref]
        raise SecretError("secret://env/%s: environment variable %s is not set"
                          % (_show_ref(ref), _show_ref(ref)), "SECRET_ENV_MISSING")
    explicit = SECRET_CONFIG_ENV in os.environ
    config_path = secret_config_path()
    config = load_secret_providers(config_path)
    if explicit and not config["exists"]:
        raise SecretError("%s: secrets config not found (%s)" % (config_path, SECRET_CONFIG_ENV),
                          "SECRET_CONFIG")
    spec = config["providers"].get(provider)
    if spec is None:
        return value
    return run_provider(provider, spec, ref, timeout_ms)


def reject_secret_user(label, value):
    if is_secret_ref(value):
        raise SecretError("%s: secret:// references are supported for the password only" % label,
                          "SECRET_UNSUPPORTED")

def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Build external data processor or report (EPF/ERF) from XML sources",
        allow_abbrev=False,
    )
    parser.add_argument("-V8Path", default="", help="Path to 1cv8.exe or its bin directory")
    parser.add_argument("-InfoBasePath", default="", help="Path to file infobase")
    parser.add_argument("-InfoBaseServer", default="", help="1C server (for server infobase)")
    parser.add_argument("-InfoBaseRef", default="", help="Infobase name on server")
    parser.add_argument("-UserName", default="", help="1C user name")
    parser.add_argument("-Password", default="", help="1C user password")
    parser.add_argument("-SourceFile", required=True, help="Path to root XML source file")
    parser.add_argument("-OutputFile", required=True, help="Path to output EPF/ERF file")
    # Что проверить в исходниках перед сборкой: modules (синтаксис в контекстах), handlers,
    # unreferenced, empty-handlers, config; off — не проверять. По умолчанию modules,handlers.
    parser.add_argument("-Checks", default="")
    # Контексты синтаксической проверки. По умолчанию ThinClient,Server.
    parser.add_argument("-Context", default="")
    # Выгрузка конфигурации, в которой будет работать обработка: её общие модули видны проверке.
    # Без параметра берётся configSrc базы из .v8-project.json.
    parser.add_argument("-ConfigSrc", default="")
    parser.add_argument("-AdditionalV8Arguments", nargs="*", default=[],
                        help="Extra 1cv8 arguments, e.g. /UseHwLicenses+")
    parser.add_argument("-AdditionalIbcmdArguments", nargs="*", default=[],
                        help="Extra ibcmd arguments in --key=value form")
    known_opts = {s.lower() for a in parser._actions for s in a.option_strings}
    argv, v8_extra, ibcmd_extra = extract_extra_args(sys.argv[1:], known_opts)
    args = ci_parse_args(parser, argv)

    args.V8Path = clean_path(args.V8Path, "-V8Path")
    args.InfoBasePath = clean_path(args.InfoBasePath, "-InfoBasePath")
    args.InfoBasePath = resolve_infobase_path(args.InfoBasePath)
    assert_infobase_exists(args.InfoBasePath)
    args.SourceFile = clean_path(args.SourceFile, "-SourceFile")
    args.SourceFile = resolve_work_path(args.SourceFile)
    args.OutputFile = clean_path(args.OutputFile, "-OutputFile")
    args.OutputFile = resolve_work_path(args.OutputFile)
    args.ConfigSrc = clean_path(args.ConfigSrc, "-ConfigSrc")
    args.ConfigSrc = resolve_work_path(args.ConfigSrc)

    # --- Resolve V8Path ---
    v8path = resolve_v8path(args.V8Path, args)
    engine = "ibcmd" if os.path.basename(v8path).lower().startswith("ibcmd") else "1cv8"

    # --- Secure command line (opt-in, 1cv8 only) ---
    secure = secure_command_line_enabled(args)
    if secure and engine != "1cv8":
        print("Error: secureCommandLine is supported for 1cv8 only (ibcmd has no parameter-file mode)")
        sys.exit(1)

    # --- Resolve additional arguments for the selected engine ---
    arg_hints = {
        "/F": "-InfoBasePath",
        "/S": "-InfoBaseServer + -InfoBaseRef",
        "/N": "-UserName",
        "/P": "-Password",
        "--db-path": "-InfoBasePath",
        "--user": "-UserName",
        "--password": "-Password",
    }
    extra_args = resolve_extra_args(engine, v8_extra, ibcmd_extra, arg_hints)
    if engine == "ibcmd" and args.InfoBaseServer and args.InfoBaseRef:
        print("Error: ibcmd supports file infobases only (use -InfoBasePath or omit for stub)")
        sys.exit(1)

    # --- Что проверяем в исходниках перед сборкой ---
    check_list = get_source_check_list(args.Checks)
    context_list = [c.strip() for c in args.Context.split(',') if c.strip()] if args.Context else []
    if not context_list:
        context_list = ['ThinClient', 'Server']
    elif check_list and 'modules' not in check_list:
        print('Error: -Context задан, но в -Checks нет modules — контексты относятся только к ней')
        sys.exit(1)
    source_dir = os.path.dirname(os.path.abspath(args.SourceFile))
    # Запросный список проверочная копия проверяет запросом-константой, а без базы запрос сверить не с чем
    object_src_dir = os.path.join(source_dir, os.path.splitext(os.path.basename(args.SourceFile))[0])
    manual_query_lists = []
    for dirpath, _, filenames in os.walk(object_src_dir):
        if 'Form.xml' in filenames:
            with open(os.path.join(dirpath, 'Form.xml'), encoding='utf-8-sig', errors='replace') as fh:
                manual_query_lists += re.findall(r'<Attribute name="([^"]+)"(?:(?!</Attribute>).)*?<ManualQuery>true</ManualQuery>', fh.read(), re.S)

    def print_manual_query_hint(platform_text):
        if not auto_created_base or not manual_query_lists or not platform_text:
            return
        if '\u041d\u0435\u0432\u0435\u0440\u043d\u043e \u0443\u043a\u0430\u0437\u0430\u043d\u0430 \u0433\u043b\u0430\u0432\u043d\u0430\u044f \u0442\u0430\u0431\u043b\u0438\u0446\u0430' in platform_text or any(
                f'\u041d\u0435\u0432\u0435\u0440\u043d\u044b\u0439 \u043f\u0443\u0442\u044c \u043a \u0434\u0430\u043d\u043d\u044b\u043c: "{n}.' in platform_text for n in manual_query_lists):
            print('[note] A form with a manual-query dynamic list cannot be built without an infobase: specify the database')
    check_config_src = resolve_config_src(args) if check_list else None

    def new_stub_base(base_path, embed):
        # The stub runs its own platform processes (CREATEINFOBASE, LoadConfigFromFiles,
        # UpdateDBCfg) — they need the same extra arguments as the final build. Only the
        # explicit ones are forwarded: the stub reads .v8-project.json itself.
        stub_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stub-db-create.py")
        stub_cmd = [sys.executable, stub_script, "-SourceDir", source_dir, "-V8Path", v8path,
                    "-TempBasePath", base_path]
        if embed:
            stub_cmd += ["-EmbedSourceFile", args.SourceFile]
        if embed and check_config_src:
            stub_cmd += ["-ConfigSrc", check_config_src]
        if v8_extra:
            stub_cmd += ["-AdditionalV8Arguments"] + list(v8_extra)
        if ibcmd_extra:
            stub_cmd += ["-AdditionalIbcmdArguments"] + list(ibcmd_extra)
        return subprocess.run(stub_cmd, capture_output=False).returncode

    # --- Auto-create stub database if no connection specified ---
    auto_created_base = None
    check_base = None
    check_base_path = None
    if not args.InfoBasePath and (not args.InfoBaseServer or not args.InfoBaseRef):
        auto_base_path = os.path.join(tempfile.gettempdir(), f"epf_stub_db_{random.randint(0, 999999)}")
        print("No database specified. Creating temporary stub database...")
        if new_stub_base(auto_base_path, bool(check_list)) != 0:
            # С внедрённой обработкой база падает прежде всего из-за самих исходников
            # (пример: DefaultForm на несуществующую форму) — говорить про базу значит увести не туда.
            if check_list:
                print('Error: платформа не приняла исходники при подготовке проверки — сборка отменена')
                print('  сообщение платформы выше; имя объекта в нём конфигурационное: DataProcessor/Report = проверяемая внешняя обработка/отчёт')
            else:
                print("Error: failed to create stub database")
            sys.exit(1)
        args.InfoBasePath = auto_base_path
        auto_created_base = auto_base_path
        if check_list:
            check_base_path = auto_base_path
    elif check_list:
        # Базу указали снаружи: класть проверяемую обработку в чужую конфигурацию нельзя, поэтому под
        # проверку поднимается своя временная база, а сборка идёт на указанной.
        check_base = os.path.join(tempfile.gettempdir(), f"epf_check_db_{random.randint(0, 999999)}")
        print("Creating temporary database for the source check...")
        if new_stub_base(check_base, True) != 0:
            print('Error: платформа не приняла исходники при подготовке проверки — сборка отменена')
            print('  сообщение платформы выше; имя объекта в нём конфигурационное: DataProcessor/Report = проверяемая внешняя обработка/отчёт')
            sys.exit(1)
        check_base_path = check_base

    # --- Validate source file ---
    if not os.path.isfile(args.SourceFile):
        print(f"Error: source file not found: {args.SourceFile}")
        sys.exit(1)

    # --- Проверка исходников платформой: сломанный .epf до пользователя доезжать не должен ---
    if check_list and check_base_path:
        # Проверку ведёт 1cv8, поэтому ibcmd-шные дополнительные аргументы ей не отдаём.
        check_extra = [] if engine == "ibcmd" else extra_args
        found = invoke_source_check(v8path, check_base_path,
                                    get_check_flags(check_list, context_list), source_dir, check_extra,
                                    check_config_src)
        if found:
            if auto_created_base and os.path.exists(auto_created_base):
                shutil.rmtree(auto_created_base, ignore_errors=True)
            if check_base and os.path.exists(check_base):
                shutil.rmtree(check_base, ignore_errors=True)
            sys.exit(1)

    # --- Ensure output directory exists ---
    out_dir = os.path.dirname(args.OutputFile)
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)

    # --- Temp dir ---
    temp_dir = os.path.join(tempfile.gettempdir(), f"epf_build_{random.randint(0, 999999)}")
    os.makedirs(temp_dir, exist_ok=True)

    try:
        try:
            reject_secret_user("-UserName", args.UserName)
            args.Password = resolve_secret(args.Password)
        except SecretError as e:
            print("Error: %s" % e)
            sys.exit(1)
        if engine == "ibcmd":
            # --- ibcmd branch: build EPF/ERF via config import --out ---
            src_dir = os.path.dirname(os.path.abspath(args.SourceFile))
            arguments = ["infobase", "config", "import", src_dir, f"--out={args.OutputFile}", f"--db-path={args.InfoBasePath}"]
            ib_data = tempfile.mkdtemp(prefix="ibcmd_data_")
            atexit.register(shutil.rmtree, ib_data, ignore_errors=True)
            if args.UserName:
                arguments.append(f"--user={args.UserName}")
            if args.Password:
                arguments.append(f"--password={args.Password}")
            arguments.append(f"--data={ib_data}")
            arguments.extend(extra_args)
            print(f"Running: ibcmd {' '.join(format_args_for_display(arguments, engine))}")
            result = run_ibcmd([v8path] + arguments, warn_no_user=False)
            exit_code = result.returncode
            out_missing = exit_code == 0 and not output_nonempty(args.OutputFile)
            if out_missing:
                exit_code = 1
            if exit_code == 0:
                print(f"External data processor/report built successfully: {args.OutputFile}")
            elif out_missing:
                print(f"Error: exit code 0 but no non-empty file at {args.OutputFile} — build produced no output")
            else:
                print(f"Error building external data processor/report (code: {exit_code})")
            print_platform_output(result)
            if exit_code != 0:
                print_manual_query_hint((result.stdout or '') + (result.stderr or ''))
            sys.exit(exit_code)

        # --- Build arguments ---
        arguments = ["DESIGNER"]

        if args.InfoBaseServer and args.InfoBaseRef:
            arguments += ["/S", f'"{args.InfoBaseServer}/{args.InfoBaseRef}"']
        else:
            arguments += ["/F", f'"{args.InfoBasePath}"']

        if args.UserName:
            arguments.append('/N' + quote_text(args.UserName))
        if args.Password:
            arguments.append('/P' + quote_text(args.Password))

        arguments += ["/LoadExternalDataProcessorOrReportFromFiles", f'"{args.SourceFile}"', f'"{args.OutputFile}"']

        # --- Output ---
        out_file = os.path.join(temp_dir, "build_log.txt")
        arguments += ["/Out", f'"{out_file}"']
        arguments.append("/DisableStartupDialogs")
        arguments.extend(quote_if_needed(a) for a in extra_args)

        # --- Execute ---
        plan = build_platform_launch(v8path, arguments, engine, secure)
        print(f"Running: 1cv8.exe {plan['display']}")
        if plan["command_file"]:
            print(f"Command: {plan['projection']}")
        try:
            result = run_v8(v8path, plan["arguments"])
        finally:
            remove_platform_launch(plan)
        exit_code = result.returncode

        # --- Result ---
        # Postcondition: exit 0 without a non-empty output file is a false success.
        out_missing = exit_code == 0 and not output_nonempty(args.OutputFile)
        if out_missing:
            exit_code = 1
        if exit_code == 0:
            print(f"Build completed successfully: {args.OutputFile}")
        elif out_missing:
            print(f"Error: exit code 0 but no non-empty file at {args.OutputFile} — build produced no output")
        else:
            print(f"Error building (code: {exit_code})")

        log_content = ""
        if os.path.isfile(out_file):
            try:
                with open(out_file, "r", encoding="utf-8-sig") as f:
                    log_content = f.read()
                if log_content:
                    print("--- Log ---")
                    print(log_content)
                    print("--- End ---")
            except Exception:
                pass

        print_platform_output(result)
        if exit_code != 0:
            print_manual_query_hint((log_content or '') + (result.stdout or ''))
        sys.exit(exit_code)

    finally:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        if auto_created_base and os.path.exists(auto_created_base):
            shutil.rmtree(auto_created_base, ignore_errors=True)
        if check_base and os.path.exists(check_base):
            shutil.rmtree(check_base, ignore_errors=True)


if __name__ == "__main__":
    main()
