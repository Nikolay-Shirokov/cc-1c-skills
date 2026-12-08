#!/usr/bin/env python3
# db-repo v1.29 — 1C configuration repository operations
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
# NB: движок только 1cv8 — ibcmd работу с хранилищем не поддерживает (нет такого режима).
"""Работа с хранилищем конфигурации 1С.

Захват и помещение объектов, получение изменений, подключение базы к хранилищу,
история версий, администрирование хранилища.
"""

import argparse
import glob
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


# --- Additional platform arguments ---
# Свои ключи: доп. аргументами нельзя ни подсунуть вторую пакетную операцию, ни подменить
# реквизиты хранилища. Список команд перечислен поимённо — arg_key_match считает совпадением
# только точное имя или имя с не-буквой следом, поэтому общий префикс ключи не покрыл бы.
V8_OWNED_KEYS = [
    "DESIGNER", "ENTERPRISE", "CREATEINFOBASE", "CONFIG",
    "/F", "/S", "/N", "/P", "/Out", "/DisableStartupDialogs", "/DisableStartupMessages",
    "/ConfigurationRepositoryF", "/ConfigurationRepositoryN", "/ConfigurationRepositoryP",
    "/ConfigurationRepositoryLock", "/ConfigurationRepositoryUnlock",
    "/ConfigurationRepositoryCommit", "/ConfigurationRepositoryUpdateCfg",
    "/ConfigurationRepositoryBindCfg", "/ConfigurationRepositoryUnbindCfg",
    "/ConfigurationRepositoryDumpCfg", "/ConfigurationRepositoryReport",
    "/ConfigurationRepositoryCreate", "/ConfigurationRepositoryAddUser",
    "/ConfigurationRepositoryCopyUsers", "/ConfigurationRepositorySetLabel",
    "/ConfigurationRepositoryOptimizeData", "/ConfigurationRepositoryClearCache",
    "/ConfigurationRepositoryClearLocalCache", "/ConfigurationRepositoryClearGlobalCache",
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

IBCMD_OWNED_KEYS = []
V8_SECRET_KEYS = ["/P", "/UC", "/WSP", "/AWSP", "/N", "/ConfigurationRepositoryN", "/ConfigurationRepositoryP", "-User", "-Pwd"]
IBCMD_SECRET_KEYS = []

# Известные ключи хранилища — всё, что начинается с /ConfigurationRepository и не совпало с ними,
# это опечатка или усечение. Отдельная проверка нужна потому, что усечённый ключ платформа НЕ
# считает ошибкой: она открывает конфигуратор интерактивно и висит вечно (в /Out только BOM).
REPO_KNOWN_KEYS = [k for k in V8_OWNED_KEYS if k.startswith("/ConfigurationRepository")]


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


def describe_exit(code):
    """Annotate an abnormal process exit code so a crash isn't reported as a bare number.
    Batch 1C in a broken/headless environment (no GUI session, no license) can crash mid-run
    instead of returning a clean error, possibly leaving the infobase locked or half-mutated."""
    if code is None:
        return ""
    win = {
        3221225477: "0xC0000005 (access violation)", -1073741819: "0xC0000005 (access violation)",
        3221225781: "0xC0000135 (missing DLL)", -1073741515: "0xC0000135 (missing DLL)",
        3221226505: "0xC0000409 (stack overrun)", -1073740791: "0xC0000409 (stack overrun)",
    }
    if code in win:
        return f" — abnormal termination, exception {win[code]}; the infobase may be left in an inconsistent state; verify it before retrying"
    if -64 <= code < 0:
        try:
            import signal
            name = signal.Signals(-code).name
        except (ValueError, AttributeError):
            name = f"signal {-code}"
        return (f" — process terminated by {name} (abnormal termination, not a normal exit); "
                "the infobase may be left in an inconsistent state; verify it before retrying")
    return ""





def assert_no_truncated_repo_keys(arglist):
    for tok in arglist:
        if not tok.lower().startswith("/configurationrepository"):
            continue
        if not any(arg_key_match(tok, k) for k in REPO_KNOWN_KEYS):
            print("Error: unknown configuration repository key '%s' — the platform would open "
                  "the Designer interactively and hang instead of failing" % tok)
            sys.exit(1)


def resolve_extra_args(v8_extra, hints):
    """Движок только 1cv8, поэтому ветки ibcmd (в остальных db-* она есть) здесь нет."""
    # Список через запятую — соглашение -AdditionalV8Arguments (powershell -File не биндит массив)
    v8_extra = [p for tok in v8_extra for p in str(tok).split(",") if p]
    extra = project_extra_args("v8args") + list(v8_extra)
    if extra:
        assert_extra_args(extra, "1cv8", hints)
        assert_no_truncated_repo_keys(extra)
    return extra


# --- Запись базы в .v8-project.json ---
# Модель не передаёт ни путь к платформе конкретной базы, ни реквизиты хранилища: скрипт
# сопоставляет параметры соединения с записью в databases[] и берёт их оттуда. Тот же приём,
# что в cf-edit.py (сопоставление по configSrc).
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


def resolve_repository_settings(args):
    """Возвращает dict path/user/password/from_registry. Явные -Repository* сильнее реестра."""
    db_rec = find_project_database(args)
    rec = None
    if db_rec:
        if args.Extension:
            # У расширения СВОЁ хранилище со своим путём (проверено): выбирается парой
            # /ConfigurationRepositoryF"<путь расширения>" + -Extension "<Имя>".
            for ext in db_rec.get("extensions") or []:
                if (ext.get("name") or "").lower() == args.Extension.lower():
                    rec = ext.get("repository")
                    break
        else:
            rec = db_rec.get("repository")
    path = args.RepositoryPath or ((rec or {}).get("path") or None)
    user = args.RepositoryUser or ((rec or {}).get("user") or None)
    # Пустой пароль = отсутствующий: 1С требует опускать ключ целиком, а не передавать пустое значение.
    pwd = args.RepositoryPassword or ((rec or {}).get("password") or None)
    return {
        "path": path.strip().strip('"') if path else None,
        "user": user,
        "password": pwd,
        "from_registry": bool(rec and rec.get("path")),
    }


def repository_args(repo):
    """Ключи доступа к хранилищу. Форма — кавычки ВНУТРИ токена, как у /N и /P."""
    a = []
    if not repo or not repo.get("path"):
        return a
    a.append('/ConfigurationRepositoryF"%s"' % repo["path"])
    if repo.get("user"):
        a.append('/ConfigurationRepositoryN' + quote_text(repo["user"]))
    if repo.get("password"):
        a.append('/ConfigurationRepositoryP' + quote_text(repo["password"]))
    return a


# --- Список объектов ---
# Наружу — один формат: плоский список имён, как у db-dump-xml -Mode Partial -Objects.
# Платформенный XML (http://v8.1c.ru/8.3/config/objects) генерируется здесь и модели не показывается.
#
# Нормализовать имена не нужно: платформа принимает и русские, и английские имена типов
# (Catalog.Склады → «Объект захвачен: Справочник.Склады») и подчинённые пути в обеих раскладках.
CONFIG_ROOT_ALIASES = ["Конфигурация", "Configuration"]

# Подчинённые сущности, которые НЕ являются объектами хранилища: в XML владельца они записаны
# вложенным определением, своего файла и UUID у них нет — захватывать нечего. Отдельными объектами
# регистрируются только те, кто записан ССЫЛКОЙ по имени: форма, макет, команда.
# Платформа на такой запрос отвечает «Загруженный список объектов пуст» — без имени и без причины.
INLINE_CHILD_KINDS = [
    "Реквизит", "Attribute",
    "СтандартныйРеквизит", "StandardAttribute",
    "РеквизитАдресации", "AddressingAttribute",
    "ТабличнаяЧасть", "TabularSection",
    "Измерение", "Dimension",
    "Ресурс", "Resource",
    "Графа", "Column",
    "ЗначениеПеречисления", "EnumValue",
    "ПризнакУчета", "ПризнакУчёта", "AccountingFlag",
    "ПризнакУчетаСубконто", "ПризнакУчётаСубконто", "ExtDimensionAccountingFlag",
]


def xml_attr(value):
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def requested_objects(args):
    """Плоский список имён из -Objects и/или -ObjectsFile. Пустой список = вся конфигурация."""
    out = []
    if args.Objects:
        out += [s.strip() for s in args.Objects.split(",") if s.strip()]
    if args.ObjectsFile:
        if not os.path.exists(args.ObjectsFile):
            print("Error: -ObjectsFile not found: %s" % args.ObjectsFile)
            sys.exit(1)
        with open(args.ObjectsFile, encoding="utf-8-sig") as f:
            out += [s.strip() for s in f.read().splitlines()
                    if s.strip() and not s.strip().startswith("#")]
    seen = {}
    uniq = []
    for name in out:
        if name.lower() not in seen:
            seen[name.lower()] = True
            uniq.append(name)
    return uniq


def resolve_lockable_objects(names):
    """Заменяет части объекта на сам объект. Это не сужение и не расширение запроса: владелец —
    минимально возможная единица захвата для того, что просили."""
    out = []
    notes = []
    for n in names:
        segs = n.split(".")
        resolved = n
        if len(segs) >= 3 and segs[2] in INLINE_CHILD_KINDS:
            resolved = "%s.%s" % (segs[0], segs[1])
            notes.append("%s -> %s" % (n, resolved))
        if resolved not in out:
            out.append(resolved)
    if notes:
        print("[note] части объекта отдельно не захватываются — взят объект-владелец:")
        for x in notes:
            print("  %s" % x)
    return out


def write_objects_list_xml(names, path, with_children):
    """Пишет платформенный XML со списком объектов, возвращает путь к файлу."""
    child = "true" if with_children else "false"
    lines = ['<Objects xmlns="http://v8.1c.ru/8.3/config/objects" version="1.0">']
    for n in names:
        if n in CONFIG_ROOT_ALIASES:
            # Корень конфигурации — отдельный элемент. Нужен, чтобы добавить или удалить объект:
            # без захвата корня частичная загрузка нового объекта не проходит.
            lines.append('    <Configuration includeChildObjects="%s"/>' % child)
            continue
        esc = xml_attr(n)
        is_subsystem = bool(re.match(r"^(Подсистема|Subsystem)\.", n))
        if is_subsystem and with_children:
            # includeChildObjects у подсистемы означает вложенные ПОДСИСТЕМЫ, а её состав
            # подтягивает только вложенный <Subsystem> — поэтому под -WithChildren нужны оба.
            lines.append('    <Object fullName="%s" includeChildObjects="true">' % esc)
            lines.append('        <Subsystem includeObjectsFromSubordinateSubsystems="true"/>')
            lines.append('    </Object>')
        else:
            lines.append('    <Object fullName="%s" includeChildObjects="%s"/>' % (esc, child))
    lines.append('</Objects>')
    with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return path


# --- Разбор лога операции ---
# Платформа отчитывается ПОСТРОЧНО, и код возврата про фактический результат не говорит:
# захват не атомарен (код 1 при реально захваченном объекте), а все no-op'ы дают код 0.
def read_repo_log(log_text):
    r = {
        "locked": [], "locked_by_other": [], "received": [], "committed": [],
        "unchanged": [], "unlocked": [], "not_locked": [], "modified": [], "missing": [],
        "has_operation_block": False, "raw": log_text,
    }
    if not log_text:
        return r
    in_missing = False
    for raw in log_text.splitlines():
        line = raw.strip()
        if not line:
            in_missing = False
            continue
        if re.match(r"^-+\s*Начало операции с хранилищем", line):
            r["has_operation_block"] = True
            in_missing = False
            continue
        if re.match(r"^-+\s*Операция с хранилищем", line):
            in_missing = False
            continue
        if line.startswith("Объекты, отсутствующие в обеих конфигурациях"):
            in_missing = True
            continue
        if in_missing:
            r["missing"].append(line)
            continue
        m = re.match(r"^Объект захвачен для редактирования другим пользователем:\s*(.+?)\s*\((.+?)\)\s*$", line)
        if m:
            r["locked_by_other"].append({"name": m.group(1), "holder": m.group(2)})
            continue
        for pattern, key in (
            (r"^Объект захвачен для редактирования:\s*(.+)$", "locked"),
            (r"^Объект получен из хранилища:\s*(.+)$", "received"),
            (r"^Объект помещен в хранилище:\s*(.+)$", "committed"),
            (r"^Объект не был изменен:\s*(.+)$", "unchanged"),
            (r"^Захват объекта отменен:\s*(.+)$", "unlocked"),
            (r"^Объект не захвачен для редактирования:\s*(.+)$", "not_locked"),
            (r"^Объект '(.+?)' был изменен", "modified"),
        ):
            m = re.match(pattern, line)
            if m:
                r[key].append(m.group(1).strip())
                break
    return r


# --- Полученные объекты → готовая команда перевыгрузки ---
# Захват и обновление МОЛЧА подтягивают свежие версии в локальную конфигурацию. Если после этого
# загрузить старые исходники, чужие изменения откатятся без единой ошибки. Выгрузку не делаем сами
# (она затрёт локальные правки) — печатаем готовую команду.
def owner_objects(names):
    owners = []
    for n in names:
        parts = n.split(".")
        if len(parts) == 1:
            continue  # корень конфигурации: частично по имени не выгружается
        owner = "%s.%s" % (parts[0], parts[1]) if len(parts) > 2 else n
        if owner not in owners:
            owners.append(owner)
    return owners


def print_received_warning(received):
    if not received:
        return
    print("")
    print("[warning] локальная конфигурация изменена, получено объектов из хранилища: %d" % len(received))
    for n in received[:LIST_LIMIT]:
        print("  %s" % n)
    if len(received) > LIST_LIMIT:
        print("  … и ещё %d" % (len(received) - LIST_LIMIT))
    owners = owner_objects(received)
    has_root = any(len(n.split(".")) == 1 for n in received)
    if owners:
        list_path = os.path.join(tempfile.gettempdir(), "db-repo-received-%d.txt" % random.randint(1, 2 ** 31))
        with open(list_path, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write("\n".join(owners) + "\n")
        print("Исходники в проекте устарели по этим объектам. Перевыгрузите их ПЕРЕД правкой,")
        print("иначе частичная загрузка старых исходников молча откатит чужие изменения:")
        print('  /db-dump-xml <база> <каталог> -Mode Partial -ObjectsFile "%s"' % list_path)
    if has_root:
        print("Получен корень конфигурации — по имени он частично не выгружается,")
        print("используйте /db-dump-xml -Mode Changes.")


# --- Подкоманды ---
# Ключ выбирается по таблице: произвольный ключ задать нельзя. Неизвестная подкоманда — ошибка,
# а не проброс: платформа на неизвестный ключ открывает конфигуратор и висит.
COMMAND_KEYS = {
    "lock": "/ConfigurationRepositoryLock",
    "unlock": "/ConfigurationRepositoryUnlock",
    "commit": "/ConfigurationRepositoryCommit",
    "update": "/ConfigurationRepositoryUpdateCfg",
    "connect": "/ConfigurationRepositoryBindCfg",
    "disconnect": "/ConfigurationRepositoryUnbindCfg",
    "report": "/ConfigurationRepositoryReport",
    "dump-cfg": "/ConfigurationRepositoryDumpCfg",
    "create": "/ConfigurationRepositoryCreate",
    "add-user": "/ConfigurationRepositoryAddUser",
    "copy-users": "/ConfigurationRepositoryCopyUsers",
    "set-label": "/ConfigurationRepositorySetLabel",
    "optimize": "/ConfigurationRepositoryOptimizeData",
    "clear-cache": "/ConfigurationRepositoryClearCache",
}

# Прощающий ввод: синонимы намеренно НЕ документируются, в SKILL.md одна каноничная форма.
COMMAND_ALIASES = {
    "capture": "lock", "захватить": "lock",
    "release": "unlock", "отменить-захват": "unlock",
    "put": "commit", "поместить": "commit",
    "pull": "update", "получить": "update", "update-cfg": "update",
    "bind": "connect",
    "dumpcfg": "dump-cfg", "dump": "dump-cfg",
    "adduser": "add-user", "copyusers": "copy-users", "setlabel": "set-label",
    "clearcache": "clear-cache", "optimize-data": "optimize",
}


def resolve_command(raw):
    c = raw.strip().lower()
    # unbind отличается от unlock одной буквой, а последствия разные: отмена захвата против
    # отключения базы от хранилища. Молча угадывать нельзя.
    if c == "unbind":
        print("Error: 'unbind' is ambiguous — did you mean 'unlock' (release captured objects) "
              "or 'disconnect' (detach the base from the repository)?")
        sys.exit(1)
    c = COMMAND_ALIASES.get(c, c)
    if c not in COMMAND_KEYS:
        print("Error: unknown command '%s'. Known: %s" % (raw, ", ".join(sorted(COMMAND_KEYS))))
        sys.exit(1)
    return c


# --- Вердикт ---
# Код возврата платформы про фактический результат не говорит: захват и помещение НЕ атомарны
# (код 1 при реально захваченном объекте), а все no-op'ы дают код 0. Меряем не «изменилось ли»,
# а «достигнуто ли запрошенное»: достигнуто, в том числе уже было — 0; частично — 0 с поимённым
# предупреждением; не достигнуто ничего — 1.
def object_key(name):
    """Ключ для сопоставления запрошенного с тем, что назвала платформа. Имена типов в паре
    «запрос ↔ лог» бывают на разных языках: платформа ПРИНИМАЕТ Catalog.Номенклатура, а
    ОТВЕЧАЕТ всегда Справочник.Номенклатура. Поэтому сравниваем только собственные имена —
    нечётные сегменты пути; они в обеих раскладках одинаковы, и карта типов не нужна.
    Цена приёма: Справочник.Х и Документ.Х дают один ключ. Влияет только на формулировку
    вердикта, не на выполненную операцию."""
    segs = name.split(".")
    own = segs[1::2]
    if not own:
        own = [segs[0]]
    return ".".join(own).lower()


# Операция над всей конфигурацией перечисляет тысячи объектов. Печатаем начало списка,
# остальное кладём в файл: модели нужен факт и путь, а не простыня.
LIST_LIMIT = 20


def save_object_list(names, key):
    if not key:
        key = "objects"
    path = os.path.join(tempfile.gettempdir(), "db-repo-%s-%d.txt" % (key, random.randint(1, 2 ** 31)))
    with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write("\n".join(names) + "\n")
    return path


def print_repo_objects(title, names, file_key="objects"):
    if not names:
        return
    print("%s (%d):" % (title, len(names)))
    for n in names[:LIST_LIMIT]:
        print("  %s" % n)
    if len(names) > LIST_LIMIT:
        path = save_object_list(names, file_key)
        print("  … и ещё %d; полный список: %s" % (len(names) - LIST_LIMIT, path))


def write_repo_verdict(cmd, log, platform_exit, requested, report_format="", output_file=""):
    if log["missing"]:
        print("Error: objects not found in the configuration:")
        for n in log["missing"][:LIST_LIMIT]:
            print("  %s" % n)
        if len(log["missing"]) > LIST_LIMIT:
            print("  … и ещё %d; полный список: %s"
                  % (len(log["missing"]) - LIST_LIMIT, save_object_list(log["missing"], "missing")))
        print("Возможные причины:")
        print("  - опечатка в имени. Принимаются обе формы: Справочник.Номенклатура и Catalog.Номенклатура")
        print("  - база отстала от хранилища, объект появился позже — выполните /db-repo update")
        print("  - это не объект хранилища: реквизиты, табличные части, измерения и ресурсы")
        print("    отдельно не захватываются — указывайте объект-владельца")
        return 1

    if cmd == "lock":
        # Порядок вывода: факты, затем вердикт, и только потом совет. Совет длинный, и
        # между фактами и вердиктом он прятал бы главную строку.
        print_repo_objects("Захвачено", log["locked"], "locked")
        if log["locked_by_other"]:
            print("Не удалось захватить (%d):" % len(log["locked_by_other"]))
            for o in log["locked_by_other"][:LIST_LIMIT]:
                print("  %s — держит %s" % (o["name"], o["holder"]))
            if len(log["locked_by_other"]) > LIST_LIMIT:
                path = save_object_list(
                    ["%s — %s" % (o["name"], o["holder"]) for o in log["locked_by_other"]], "blocked")
                print("  … и ещё %d; полный список: %s"
                      % (len(log["locked_by_other"]) - LIST_LIMIT, path))
        if not log["locked"] and log["locked_by_other"]:
            # «Уже захвачено мной» платформа не печатает вовсе, поэтому отличить его от
            # «не захвачено» по логу нельзя — сверяем с тем, что просили. Заняты ВСЕ
            # запрошенные объекты только тогда, когда каждый из них назван занятым.
            blocked = {object_key(o["name"]) for o in log["locked_by_other"]}
            asked = [object_key(n) for n in requested]
            all_blocked = (not asked) or all(k in blocked for k in asked)
            if all_blocked:
                print("Захват не выполнен: все запрошенные объекты заняты.")
                print_received_warning(log["received"])
                return 1
            print("[warning] часть запрошенного занята другими; остальное уже было захвачено вами.")
            print("          Захваченное можно править: код возврата 0 именно поэтому.")
            print_received_warning(log["received"])
            return 0
        if not log["locked"] and platform_exit == 0:
            # Захват уже захваченного СОБОЙ: платформа не печатает ни блока операции, ни строк.
            print("Объекты уже захвачены вами — изменений не потребовалось.")
            print_received_warning(log["received"])
            return 0
        if not log["locked"]:
            print("Захват не выполнен (код %s)%s" % (platform_exit, describe_exit(platform_exit)))
            print_received_warning(log["received"])
            return 1
        if log["locked_by_other"]:
            print("[warning] захват выполнен частично — перечисленные выше объекты остались у других пользователей.")
            print("          Захваченное можно править: код возврата 0 именно поэтому.")
            print_received_warning(log["received"])
            return 0
        print_received_warning(log["received"])
        return platform_exit

    if cmd == "unlock":
        # Отмена захвата атомарна: при локальных изменениях платформа отменяет операцию целиком.
        if platform_exit != 0:
            if log["modified"]:
                print("Отмена захвата не выполнена: у объектов есть локальные изменения (%d):" % len(log["modified"]))
                for n in log["modified"][:LIST_LIMIT]:
                    print("  %s" % n)
                if len(log["modified"]) > LIST_LIMIT:
                    print("  … и ещё %d; полный список: %s"
                          % (len(log["modified"]) - LIST_LIMIT, save_object_list(log["modified"], "modified")))
                print("Поместите их (/db-repo commit) либо откажитесь от них: -Force перезапишет "
                      "объекты версией из хранилища.")
            else:
                print("Отмена захвата не выполнена (код %s)%s" % (platform_exit, describe_exit(platform_exit)))
            return 1
        print_repo_objects("Захват отменён", log["unlocked"], "unlocked")
        print_repo_objects("Не были захвачены — снимать нечего", log["not_locked"], "not-locked")
        if not log["unlocked"]:
            print("Изменений не потребовалось.")
        print_received_warning(log["received"])
        return 0

    if cmd == "commit":
        if platform_exit != 0:
            # Платформа отдаёт голую «Ошибка помещения изменений объектов в хранилище» —
            # ни объекта, ни причины, одинаково для всех причин. Диагностику даём свою.
            print("Помещение не выполнено (код %s)%s" % (platform_exit, describe_exit(platform_exit)))
            print("Платформа не называет причину. Проверьте:")
            print("  - захвачен ли объект вами: /db-repo lock")
            print("  - не держит ли его другой пользователь")
            print("  - есть ли у пользователя хранилища право на помещение")
            return 1
        print_repo_objects("Помещено в хранилище", log["committed"], "committed")
        print_repo_objects("Без изменений — не помещались", log["unchanged"], "unchanged")
        if not log["committed"]:
            print("Новая версия в хранилище НЕ создана: помещать было нечего.")
        return 0

    if cmd == "update":
        if platform_exit != 0:
            print("Получение изменений не выполнено (код %s)%s" % (platform_exit, describe_exit(platform_exit)))
            return 1
        if not log["has_operation_block"]:
            # У подключённой базы лог всегда содержит блок операции — даже когда получать нечего.
            # Его отсутствие означает, что база к хранилищу НЕ подключена, а тогда эта команда
            # молча заменяет всю конфигурацию содержимым хранилища и рапортует успех.
            print("Error: the platform reported success but printed no repository operation block.")
            print("       Похоже, база НЕ подключена к хранилищу — в этом случае команда заменяет")
            print("       всю конфигурацию базы содержимым хранилища. Проверьте состояние базы.")
            return 1
        print_repo_objects("Получено из хранилища", log["received"], "received")
        if not log["received"]:
            print("Изменений в хранилище нет — конфигурация уже актуальна.")
            return 0
        print_received_warning(log["received"])
        return 0

    if platform_exit != 0:
        print("Команда '%s' завершилась с ошибкой (код %s)%s"
              % (cmd, platform_exit, describe_exit(platform_exit)))
        # Подключение базы, у которой конфигурация уже есть, платформа отклоняет без
        # подсказки — а действие ровно одно, и оно необратимо.
        if "связанная с данным хранилищем" in (log.get("raw") or ""):
            print("[hint] за этим пользователем хранилища уже числится другая база.")
            print("       Подключить всё равно — -ForceBindAlreadyBindedUser.")
        if "Конфигурация не пустая" in (log.get("raw") or ""):
            print("[hint] в базе уже есть конфигурация. Замена её конфигурацией из хранилища —")
            print("       -ForceReplaceCfg. Операция необратима: спросите подтверждение у пользователя.")
            print("       Если база уже была подключена, понадобится ещё -ForceBindAlreadyBindedUser.")
        return 1
    print("Команда '%s' выполнена." % cmd)
    if cmd == "report" and report_format == "txt" and os.path.exists(output_file):
        with open(output_file, encoding="utf-8-sig") as f:
            lines = f.read().rstrip().splitlines()
        # Короткий отчёт печатаем целиком, длинный — не печатаем ВОВСЕ. Обрезанный отчёт
        # по версиям опаснее длинного: он читается как полный ответ, и по куску легко
        # заключить «объект не менялся». Список объектов при обрезке хотя бы очевидно неполон.
        if len(lines) <= 100:
            print("--- %s ---" % output_file)
            print(chr(10).join(lines))
            print("--- End ---")
        else:
            print("Отчёт не печатается целиком (строк: %d): %s" % (len(lines), output_file))
            print("Сузьте выборку: -NBegin -1 (только последняя версия), -NBegin/-NEnd (диапазон),")
            print("-DateBegin/-DateEnd (период), -GroupByObject (сводка по объектам).")
    return 0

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


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="1C configuration repository operations",
        allow_abbrev=False,
    )
    parser.add_argument("-Command", default="")
    parser.add_argument("-V8Path", default="")
    parser.add_argument("-InfoBasePath", default="")
    parser.add_argument("-InfoBaseServer", default="")
    parser.add_argument("-InfoBaseRef", default="")
    parser.add_argument("-UserName", default="")
    parser.add_argument("-Password", default="")
    parser.add_argument("-RepositoryPath", default="")
    parser.add_argument("-RepositoryUser", default="")
    parser.add_argument("-RepositoryPassword", default="")
    parser.add_argument("-Extension", default="")
    parser.add_argument("-Objects", default="")
    parser.add_argument("-ObjectsFile", default="")
    parser.add_argument("-WithChildren", action="store_true")
    # Операция над ВСЕЙ конфигурацией. Отдельный флаг, а не умолчание при забытом -Objects:
    # захват всей конфигурации на большой базе идёт долго и блокирует работу всей команде.
    parser.add_argument("-All", dest="All", action="store_true")
    parser.add_argument("-Comment", default="")
    parser.add_argument("-KeepLocked", action="store_true")
    parser.add_argument("-Force", action="store_true")
    parser.add_argument("-Revised", action="store_true")
    parser.add_argument("-Version", dest="Version", default="")
    parser.add_argument("-OutputFile", default="")
    # --- report ---
    parser.add_argument("-NBegin", default="")
    parser.add_argument("-NEnd", default="")
    parser.add_argument("-DateBegin", default="")
    parser.add_argument("-DateEnd", default="")
    parser.add_argument("-GroupByObject", action="store_true")
    parser.add_argument("-GroupByComment", action="store_true")
    parser.add_argument("-ReportFormat", default="txt", choices=["txt", "mxl"])
    # --- users ---
    parser.add_argument("-NewUser", default="")
    parser.add_argument("-NewUserPassword", default="")
    parser.add_argument("-Rights", default="", choices=[
        "", "ReadOnly", "LockObjects", "ManageConfigurationVersions", "Administration"])
    parser.add_argument("-RestoreDeletedUser", action="store_true")
    parser.add_argument("-SourcePath", default="")
    parser.add_argument("-SourceUser", default="")
    parser.add_argument("-SourcePassword", default="")
    # --- create / connect ---
    parser.add_argument("-NoBind", action="store_true")
    parser.add_argument("-AllowConfigurationChanges", action="store_true")
    parser.add_argument("-ChangesAllowedRule", default="", choices=[
        "", "ObjectNotEditable", "ObjectIsEditableSupportEnabled", "ObjectNotSupported"])
    parser.add_argument("-ChangesNotRecommendedRule", default="", choices=[
        "", "ObjectNotEditable", "ObjectIsEditableSupportEnabled", "ObjectNotSupported"])
    parser.add_argument("-ForceReplaceCfg", action="store_true")
    parser.add_argument("-ForceBindAlreadyBindedUser", action="store_true")
    parser.add_argument("-Label", default="")
    parser.add_argument("-CacheScope", default="local", choices=["local", "global", "db"])
    parser.add_argument("-AdditionalV8Arguments", nargs="*", default=[],
                        help="Extra 1cv8 arguments, e.g. /UseHwLicenses+")
    known_opts = {s.lower() for a in parser._actions for s in a.option_strings}
    argv, v8_extra, _ = extract_extra_args(sys.argv[1:], known_opts)
    args = ci_parse_args(parser, argv)

    args.V8Path = clean_path(args.V8Path, "-V8Path")
    args.InfoBasePath = clean_path(args.InfoBasePath, "-InfoBasePath")
    args.InfoBasePath = resolve_infobase_path(args.InfoBasePath)
    assert_infobase_exists(args.InfoBasePath)
    v8path = resolve_v8path(args.V8Path, args)

    if not args.Command:
        print("Error: -Command is required. Known: %s" % ", ".join(sorted(COMMAND_KEYS)))
        sys.exit(1)
    cmd = resolve_command(args.Command)

    if not args.InfoBasePath and not (args.InfoBaseServer and args.InfoBaseRef):
        print("Error: specify -InfoBasePath, or -InfoBaseServer together with -InfoBaseRef")
        sys.exit(1)

    repo = resolve_repository_settings(args)
    if not repo["path"]:
        if args.Extension:
            print("Error: repository path for extension '%s' is unknown — add extensions[].repository "
                  "to the database record in .v8-project.json, or pass -RepositoryPath" % args.Extension)
            print("       Note: an extension has its OWN repository with its own path.")
        else:
            print("Error: repository path is unknown — add repository to the database record "
                  "in .v8-project.json, or pass -RepositoryPath")
        sys.exit(1)

    # --- secret:// password references -------------------------------------
    try:
        reject_secret_user("-UserName", args.UserName)
        reject_secret_user("-RepositoryUser", args.RepositoryUser)
        reject_secret_user("repository.user", repo.get("user"))
        repo["password"] = resolve_secret(repo.get("password"))
        args.Password = resolve_secret(args.Password)
    except SecretError as e:
        print("Error: %s" % e)
        sys.exit(1)

    # Подтверждение деструктивных операций спрашивает модель (см. SKILL.md) — так же, как у полной
    # загрузки в db-load-xml. Здесь остаётся только то, что моделью не проверяется: команда update на
    # базе, про которую реестр не знает, что она подключена к хранилищу. На НЕподключённой базе
    # UpdateCfg молча заменяет всю конфигурацию содержимым хранилища и рапортует успех.
    if cmd == "update" and not repo["from_registry"] and not args.RepositoryPath:
        print("Error: the database record in .v8-project.json declares no repository — refusing to run update")
        print("       On a base NOT bound to a repository this command silently REPLACES the whole configuration")
        print("       with the repository content and still reports success.")
        sys.exit(1)

    object_aware = ["lock", "unlock", "commit", "update"]
    requested = resolve_lockable_objects(requested_objects(args))
    if requested and cmd not in object_aware:
        print("Error: -Objects/-ObjectsFile does not apply to '%s'" % cmd)
        sys.exit(1)

    # Операции над всей конфигурацией требуют явного -All. Умолчанием это быть не может: захват
    # всей конфигурации на большой базе идёт долго и блокирует работу всей команде, а получается
    # такой вызов от одного забытого -Objects.
    whole_config_aware = ["lock", "unlock", "commit"]
    if args.All and requested:
        print("Error: -All (whole configuration) contradicts -Objects/-ObjectsFile — pick one")
        sys.exit(1)
    if cmd in whole_config_aware and not requested and not args.All:
        print("Error: '%s' without -Objects would affect the WHOLE configuration." % cmd)
        print('       Укажите объекты: -Objects "Справочник.Номенклатура"')
        print("       Это и нужно — подтвердите явно: -All")
        sys.exit(1)
    # Корень с подчинёнными — это тоже вся конфигурация, хотя выглядит как «захвачу корень».
    if args.WithChildren:
        root_asked = [n for n in requested if n in CONFIG_ROOT_ALIASES]
        if root_asked:
            print("Error: '%s' with -WithChildren means the WHOLE configuration, not just its root." % root_asked[0])
            print("       Нужен только корень (чтобы добавить или удалить объект) — уберите -WithChildren.")
            print("       Нужна вся конфигурация — вызовите с -All вместо -Objects.")
            sys.exit(1)

    if cmd == "report" and not args.OutputFile:
        # Отчёт печатается в вывод, поэтому путь нужен только если его хотят сохранить.
        args.OutputFile = os.path.join(tempfile.gettempdir(), "db-repo-report-%d.%s" % (random.randint(1, 2 ** 31), args.ReportFormat))
    if cmd == "dump-cfg" and not args.OutputFile:
        print("Error: -OutputFile (path to the .cf file) is required for dump-cfg")
        sys.exit(1)
    if cmd == "add-user" and (not args.NewUser or not args.Rights):
        print("Error: -NewUser and -Rights are required for add-user")
        sys.exit(1)
    if cmd == "copy-users" and (not args.SourcePath or not args.SourceUser):
        print("Error: -SourcePath and -SourceUser are required for copy-users")
        sys.exit(1)
    if cmd == "set-label" and not args.Label:
        print("Error: -Label is required for set-label")
        sys.exit(1)

    arg_hints = {
        "/F": "-InfoBasePath",
        "/S": "-InfoBaseServer + -InfoBaseRef",
        "/N": "-UserName",
        "/P": "-Password",
    }
    extra_args = resolve_extra_args(v8_extra, arg_hints)

    temp_dir = os.path.join(tempfile.gettempdir(), "db_repo_%d" % random.randint(1, 2 ** 31))
    os.makedirs(temp_dir, exist_ok=True)
    try:
        # --- Соединение ---
        arguments = ["DESIGNER"]
        if args.InfoBaseServer and args.InfoBaseRef:
            arguments += ["/S", '"%s/%s"' % (args.InfoBaseServer, args.InfoBaseRef)]
        else:
            arguments += ["/F", '"%s"' % args.InfoBasePath]
        if args.UserName:
            arguments.append('/N' + quote_text(args.UserName))
        if args.Password:
            arguments.append('/P' + quote_text(args.Password))
        arguments += repository_args(repo)

        # --- Команда ---
        key = COMMAND_KEYS[cmd]
        if cmd == "clear-cache":
            key = {"local": "/ConfigurationRepositoryClearLocalCache",
                   "global": "/ConfigurationRepositoryClearGlobalCache",
                   "db": "/ConfigurationRepositoryClearCache"}[args.CacheScope]
        arguments.append(key)

        if cmd in ("dump-cfg", "report"):
            arguments.append('"%s"' % args.OutputFile)

        if cmd in object_aware and requested:
            objects_xml = write_objects_list_xml(
                requested, os.path.join(temp_dir, "objects.xml"), args.WithChildren)
            arguments += ["-Objects", '"%s"' % objects_xml]

        if cmd == "lock":
            if args.Revised:
                arguments.append("-revised")
        elif cmd == "unlock":
            if args.Force:
                arguments.append("-force")
        elif cmd == "commit":
            if args.Comment:
                # Многострочный комментарий задаётся своим -comment на каждую строку.
                for line in args.Comment.splitlines():
                    arguments += ["-comment", quote_text(line)]
            if args.KeepLocked:
                arguments.append("-keepLocked")
            if args.Force:
                arguments.append("-force")
        elif cmd == "update":
            if args.Version:
                arguments += ["-v", args.Version]
            if args.Revised:
                arguments.append("-revised")
            if args.Force:
                arguments.append("-force")
        elif cmd == "connect":
            if args.ForceBindAlreadyBindedUser:
                arguments.append("-forceBindAlreadyBindedUser")
            if args.ForceReplaceCfg:
                arguments.append("-forceReplaceCfg")
        elif cmd == "disconnect":
            if args.Force:
                arguments.append("-force")
        elif cmd == "dump-cfg":
            if args.Version:
                arguments += ["-v", args.Version]
        elif cmd == "report":
            if args.NBegin:
                arguments += ["-NBegin", args.NBegin]
            if args.NEnd:
                arguments += ["-NEnd", args.NEnd]
            if args.DateBegin:
                arguments += ["-DateBegin", '"%s"' % args.DateBegin]
            if args.DateEnd:
                arguments += ["-DateEnd", '"%s"' % args.DateEnd]
            if args.GroupByObject:
                arguments.append("-GroupByObject")
            if args.GroupByComment:
                arguments.append("-GroupByComment")
            arguments += ["-ReportFormat", args.ReportFormat]
        elif cmd == "create":
            if args.AllowConfigurationChanges:
                arguments.append("-AllowConfigurationChanges")
            if args.ChangesAllowedRule:
                arguments += ["-ChangesAllowedRule", args.ChangesAllowedRule]
            if args.ChangesNotRecommendedRule:
                arguments += ["-ChangesNotRecommendedRule", args.ChangesNotRecommendedRule]
            if args.NoBind:
                arguments.append("-NoBind")
        elif cmd == "add-user":
            arguments += ["-User", quote_text(args.NewUser)]
            if args.NewUserPassword:
                arguments += ["-Pwd", quote_text(args.NewUserPassword)]
            arguments += ["-Rights", args.Rights]
            if args.RestoreDeletedUser:
                arguments.append("-RestoreDeletedUser")
        elif cmd == "copy-users":
            arguments += ["-Path", '"%s"' % args.SourcePath]
            arguments += ["-User", quote_text(args.SourceUser)]
            if args.SourcePassword:
                arguments += ["-Pwd", quote_text(args.SourcePassword)]
            if args.RestoreDeletedUser:
                arguments.append("-RestoreDeletedUser")
        elif cmd == "set-label":
            if args.Version:
                arguments += ["-v", args.Version]
            arguments += ["-name", quote_text(args.Label)]
            if args.Comment:
                for line in args.Comment.splitlines():
                    arguments += ["-comment", quote_text(line)]

        if args.Extension:
            arguments += ["-Extension", '"%s"' % args.Extension]

        log_file = os.path.join(temp_dir, "repo_log.txt")
        arguments += ["/Out", '"%s"' % log_file]
        arguments.append("/DisableStartupDialogs")
        arguments.append("/DisableStartupMessages")
        arguments += [quote_if_needed(a) for a in extra_args]

        secure = secure_command_line_enabled(args)
        plan = build_platform_launch(v8path, arguments, "1cv8", secure)
        print(f"Running: 1cv8.exe {plan['display']}")
        if plan["command_file"]:
            print(f"Command: {plan['projection']}")
        try:
            result = run_v8(v8path, plan["arguments"])
        finally:
            remove_platform_launch(plan)
        exit_code = result.returncode

        log_text = ""
        if os.path.exists(log_file):
            # /Out — всегда UTF-8 с BOM.
            with open(log_file, encoding="utf-8-sig") as f:
                log_text = f.read()
        log = read_repo_log(log_text)
        verdict = write_repo_verdict(cmd, log, exit_code, requested,
                                     args.ReportFormat, args.OutputFile)
        # Разбор мог не покрыть причину (у commit её вовсе нет в логе) — при отказе показываем сырой лог.
        if verdict != 0 and log_text.strip():
            # Лог операции над всей конфигурацией — тысячи строк. Показываем хвост: итог и причина
            # отказа платформа пишет в конце.
            log_lines = log_text.rstrip().splitlines()
            log_limit = 200
            print("--- Log ---")
            if len(log_lines) > log_limit:
                print("[... показаны последние %d строк из %d ...]" % (log_limit, len(log_lines)))
                log_lines = log_lines[-log_limit:]
            print("\n".join(log_lines))
            print("--- End ---")
        # Реестр — не формальность: без repository реквизиты придётся передавать в каждом вызове,
        # а update откажется работать вовсе. Модель об этом не вспомнит, поэтому даём готовый блок.
        # «Соединение не установлено» у сетевого хранилища означает не отсутствие реквизитов,
        # а недоступный сервер — трактовка «добавьте repository» увела бы не туда.
        if verdict != 0 and "Соединение с хранилищем конфигурации не установлено" in log_text:
            if re.match(r"^tcp://", repo["path"] or ""):
                print("[hint] сервер хранилища недоступен по адресу %s." % repo["path"])
                print("       Проверьте, запущен ли сервер хранилища и верен ли порт (по умолчанию 1542).")
            elif re.match(r"^https?://", repo["path"] or ""):
                print("[hint] хранилище недоступно по адресу %s." % repo["path"])
                print("       Проверьте веб-сервер и публикацию хранилища.")
            else:
                print("[hint] хранилище недоступно по пути %s — проверьте путь и реквизиты."
                      % repo["path"])

        # Признак — что путь задали аргументом: значит в реестре его нет (или он другой).
        if verdict == 0 and cmd in ("create", "connect") and args.RepositoryPath:
            json_path = repo["path"].replace("\\", "\\\\")
            print("")
            print("[note] допишите хранилище в запись базы в .v8-project.json (см. /db-list):")
            if args.Extension:
                print('  "extensions": [ { "name": "%s", "repository": { "path": "%s", "user": "%s", '
                      '"password": "<пароль>" } } ]' % (args.Extension, json_path, repo["user"] or ""))
            else:
                print('  "repository": { "path": "%s", "user": "%s", "password": "<пароль>" }'
                      % (json_path, repo["user"] or ""))
        print_platform_output(result)
        sys.exit(verdict)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
