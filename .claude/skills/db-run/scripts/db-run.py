#!/usr/bin/env python3
# db-run v1.19 — Launch 1C:Enterprise
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
V8_SECRET_KEYS = ["/P", "/UC", "/WSP", "/AWSP"]
IBCMD_SECRET_KEYS = ["--password", "--token", "--db-pwd"]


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


def _redact(text, *secrets):
    """Redact literal secret values (password, user) from a display string.

    A secret is replaced only as the whole value of a credential key (/N"x", --user=x),
    never as a bare substring: replaced anywhere, a one-character password turns every
    matching digit of a path, comment or temporary name into *** and the printed command
    line can no longer be checked. Key values are already masked by
    format_args_for_display; this pass also catches the user forms it does not own yet.
    A secret with a quote reaches the command line doubled (quote_text), so both forms are
    redacted. Longest first: a shorter form replaced earlier could break a longer one that
    contains it and leave part of that secret visible."""
    forms = {f for s in secrets if s for f in (str(s), str(s).replace('"', '""'))}
    for f in sorted(forms, key=len, reverse=True):
        text = re.sub(r'((?:^|\s)(?:/\w+"|--[\w-]+=))' + re.escape(f) + r'(?="|\s|$)',
                      r"\g<1>***", text)
    return text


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


def v8_value(value):
    """A value for the 1cv8 command line. On Windows the line is joined here verbatim (see
    main), so the value is framed; on POSIX it goes as its own argv element, unframed. A quote
    inside is doubled on both: 1cv8 parses quotes inside an argv element too."""
    return quote_text(value) if os.name == "nt" else str(value).replace('"', '""')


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


def build_platform_launch(platform_path, arguments, engine, secure, secrets):
    """Launch plan: what to print, what to run, what to remove. Secure (1cv8 only): the whole
    command goes into a one-line /@ file in a private temp dir; otherwise the arguments run as
    is. The display is always a masked projection."""
    projection = _redact(" ".join(format_args_for_display(arguments, engine)), *secrets)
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
            r = subprocess.run(["icacls", d, "/inheritance:r", "/grant:r", user + ":F"],
                               capture_output=True)
            if r.returncode != 0:
                raise RuntimeError("icacls failed: " + r.stderr.decode("cp866", "replace").strip())
        elif not d.isascii() or " " in d:
            raise RuntimeError("the /@ path must be ASCII without spaces: %s" % d)
        file = os.path.join(d, "command.txt")
        enc = "cp1251" if os.name == "nt" else "utf-8"
        data = line.encode(enc)  # strict: a cp1251 UnicodeEncodeError is meaningful
        fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        with open(file, "rb") as f:
            if f.read().decode(enc) != line:
                raise RuntimeError("read-back differs from the command built")
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        hint = (" It is written in cp1251 on Windows, so a password, path or comment outside "
                "cp1251 cannot be used." if os.name == "nt" else "")
        print("Error: cannot prepare the /@ file: %s.%s Disable secureCommandLine for this base "
              "or change the value." % (e, hint))
        sys.exit(1)
    token = '/@"%s"' % file if os.name == "nt" else "/@%s" % file
    return {"arguments": [token], "display": token, "command_file": file,
            "projection": projection}


def remove_platform_launch(plan):
    if plan and plan.get("command_file"):
        shutil.rmtree(os.path.dirname(plan["command_file"]), ignore_errors=True)


def remove_stale_secure_dirs():
    """Фоновый запуск не ждёт GUI: /@-файл нельзя удалить сразу. Устаревшие каталоги
    (старше суток) подметаем при следующем запуске."""
    root = "/tmp" if os.name != "nt" else tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    now = time.time()
    for name in names:
        if not name.startswith("1c_secure_"):
            continue
        p = os.path.join(root, name)
        try:
            if now - os.path.getmtime(p) > 24 * 3600:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Launch 1C:Enterprise",
        allow_abbrev=False,
    )
    parser.add_argument("-V8Path", default="")
    parser.add_argument("-InfoBasePath", default="")
    parser.add_argument("-InfoBaseServer", default="")
    parser.add_argument("-InfoBaseRef", default="")
    parser.add_argument("-UserName", default="")
    parser.add_argument("-Password", default="")
    parser.add_argument("-Execute", default="")
    parser.add_argument("-CParam", default="")
    parser.add_argument("-URL", default="")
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
    args.Execute = clean_path(args.Execute, "-Execute")

    v8path = resolve_v8path(args.V8Path, args)

    # --- Resolve additional arguments ---
    # 1C:Enterprise is always launched by 1cv8 — ibcmd has no interactive mode.
    engine = "1cv8"
    arg_hints = {
        "/F": "-InfoBasePath",
        "/S": "-InfoBaseServer + -InfoBaseRef",
        "/N": "-UserName",
        "/P": "-Password",
        "/Execute": "-Execute",
        "/C": "-CParam",
        "/URL": "-URL",
    }
    extra_args = resolve_extra_args(engine, v8_extra, ibcmd_extra, arg_hints)

    # --- Validate connection ---
    if not args.InfoBasePath and (not args.InfoBaseServer or not args.InfoBaseRef):
        print("Error: specify -InfoBasePath or -InfoBaseServer + -InfoBaseRef")
        sys.exit(1)
    remove_stale_secure_dirs()

    # --- Build arguments ---
    arguments = ["ENTERPRISE"]

    if args.InfoBaseServer and args.InfoBaseRef:
        arguments.extend(["/S", v8_value(f"{args.InfoBaseServer}/{args.InfoBaseRef}")])
    else:
        arguments.extend(["/F", v8_value(args.InfoBasePath)])

    if args.UserName:
        arguments.append("/N" + v8_value(args.UserName))
    if args.Password:
        arguments.append("/P" + v8_value(args.Password))

    # --- Optional params ---
    execute = args.Execute
    if execute:
        ext = os.path.splitext(execute)[1].lower()
        if ext == ".erf":
            print("[WARN] /Execute does not support ERF files (external reports).")
            print(f"       Open the report via File -> Open: {execute}")
            print("       Launching database without /Execute.")
            execute = ""

    if execute:
        arguments.extend(["/Execute", v8_value(execute)])
    if args.CParam:
        # Параметр запуска — свободный текст (часто JSON): кавычка внутри удваивается, иначе
        # Предприятие молча обрезает его на ней (замер 2026-11-14).
        arguments.extend(["/C", v8_value(args.CParam)])
    if args.URL:
        arguments.extend(["/URL", v8_value(args.URL)])

    arguments.append("/DisableStartupDialogs")
    arguments.extend(quote_if_needed(a) if os.name == "nt" else a for a in extra_args)

    # --- Execute (background) ---
    # Redact the password/user before printing the command line — never leak secrets.
    secure = secure_command_line_enabled(args)
    plan = build_platform_launch(v8path, arguments, engine, secure, [args.Password, args.UserName])
    print(f"Running: 1cv8.exe {plan['display']}")
    if plan["command_file"]:
        print(f"Command file: {plan['projection']}")
    # On Windows list2cmdline would turn a quote inside a value into «\\"», which 1cv8 does not
    # read (замер 2026-11-14) — the command line is handed over ready-made, as in run_v8.
    if os.name == "nt":
        proc = subprocess.Popen('"' + v8path + '" ' + " ".join(plan["arguments"]))
    else:
        proc = subprocess.Popen([v8path] + plan["arguments"])

    # --- Bounded early-exit check ---
    # The launch is a background GUI process, so we don't wait for completion. But a process
    # that dies within the first ~1.5s never really started (bad base, no display, license) —
    # report that honestly instead of a blind "launched".
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.2)
    rc = proc.poll()
    if rc is not None:
        if plan["command_file"]:
            remove_platform_launch(plan)
        print(f"Error: 1C:Enterprise exited immediately (code: {rc})")
        sys.exit(rc if rc and rc > 0 else 1)
    if plan["command_file"]:
        if proc.poll() is not None:
            remove_platform_launch(plan)
        else:
            print("[note] the /@ file stays until the platform has read it; stale 1c_secure_* dirs are removed on the next run")
    print(f"PID: {proc.pid}")
    print("1C:Enterprise launched")


if __name__ == "__main__":
    main()
