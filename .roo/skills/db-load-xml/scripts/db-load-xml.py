#!/usr/bin/env python3
# db-load-xml v1.47 — Load 1C configuration from XML files
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import atexit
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
import xml.etree.ElementTree as ET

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
    "-Extension", "-AllExtensions",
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
    "--user", "--password", "--extension",
]
V8_SECRET_KEYS = ["/P", "/UC", "/WSP", "/AWSP", "/N", "/ConfigurationRepositoryN", "/ConfigurationRepositoryP"]
IBCMD_SECRET_KEYS = ["--password", "--token", "--db-pwd", "--user"]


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


# Сообщения платформы про хранилище конфигурации называют причину, но не действие. Действие
# дописываем сами: без него модель упирается в отказ и не знает, чем его лечить.
def write_repository_hints(log_text):
    if not log_text:
        return
    if "текущая конфигурация помещена в хранилище" in log_text:
        print("[hint] полная загрузка в базу, подключённую к хранилищу, невозможна.")
        print("       Используйте -Mode Partial, предварительно захватив объекты: /db-repo lock")
    for m in re.finditer(r"объект метаданных (\S+) не захвачен в хранилище", log_text):
        obj = m.group(1)
        if obj == "Configuration":
            print("[hint] не захвачен корень конфигурации — он нужен, чтобы добавить или удалить объект:")
            print('       /db-repo lock <база> -Objects "Конфигурация"')
        else:
            print('[hint] объект не захвачен в хранилище: /db-repo lock <база> -Objects "%s"' % obj)
    if "Соединение с хранилищем конфигурации не установлено" in log_text:
        print("[hint] соединение с хранилищем не установлено. Две причины:")
        print('       реквизиты неизвестны — добавьте "repository" в запись базы в .v8-project.json (см. /db-list);')
        print("       либо хранилище недоступно — для сетевого проверьте сервер хранилища и порт.")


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


def print_whole_config_scope_hint(file_list, extension=""):
    """Список задаёт объекты метаданных, а не только файлы: вместе с объектом платформа грузит его
    дочерние объекты. Корневой Configuration.xml — это объект «Конфигурация», поэтому список с ним
    загружает конфигурацию целиком. Замерено на 1cv8 и ibcmd."""
    if not any(x.replace("\\", "/").lower() == "configuration.xml" for x in file_list):
        return
    what = "расширения" if extension else "конфигурации"
    print(f"[ВНИМАНИЕ] В списке Configuration.xml — платформа выполнит ПОЛНУЮ загрузку {what},")
    print("  а не только перечисленных объектов.")


def find_silent_rejections(log_text):
    """Строки лога, о которых платформа сообщает, НЕ поднимая код возврата.

    Метаданные отброшены или конфигурация нерабочая, а операция при этом «успешна».
    Возвращает подошедшие строки.

    Копия этой функции есть в каждом навыке, который читает /Out-лог загрузки (навыки
    автономны). Держать копии одинаковыми — сознательно: разошедшиеся копии сводят на нет
    весь смысл.
    """
    patterns = [
        "Неверное свойство объекта метаданных",
        "не входит в состав объекта метаданных",
        "Неизвестное имя типа",
        "Неизвестный объект метаданных",
        "Ни один из документов не является регистратором для регистра",
        "Неверное значение перечисления",
        "не может быть приведен к типу",
        # Режим совместимости выше платформы: объекты в базу не попадают, отказ приходит в
        # рантайме. Обрезано до инвариантной части — конкретная версия в сообщении меняется.
        "Для работы с конфигурацией необходима версия платформы не меньше",
    ]
    found = []
    if log_text:
        for line in log_text.splitlines():
            for pat in patterns:
                if pat in line:
                    found.append(line.strip())
                    break
    return found


def run_apply_check(exe, conn_args, extension, extra_args, secure=False):
    """Постусловие применимости расширения: платформа отчитывается успехом и о расширении,
    которое не применит — отказ всплывает лениво, при первом вызове метода, записью в журнал
    регистрации.

    Запуск ОБЯЗАТЕЛЬНО отдельный. Дописать эту команду в строку операции нельзя: в одной
    командной строке DESIGNER выполняет только ПОСЛЕДНЮЮ пакетную команду, остальные молча
    отбрасывает — проверено на 8.3.24, /LoadConfigFromFiles вместе с
    /CheckCanApplyConfigurationExtensions завершились кодом 0 с пустым логом, и загрузка не
    состоялась.

    Проверку умеет только 1cv8; если навык работал через ibcmd, берём соседний файл.
    """
    exe_dir = os.path.dirname(exe)
    leaf = os.path.basename(exe)
    if leaf.lower().startswith("ibcmd"):
        v8 = os.path.join(exe_dir, "1cv8" + os.path.splitext(leaf)[1])
    else:
        v8 = exe
    if not os.path.isfile(v8):
        return {"skipped": True, "reason": f"1cv8 not found at {v8}", "exit": 0, "lines": []}
    temp_dir = tempfile.mkdtemp(prefix="apply_check_")
    try:
        a = ["DESIGNER"] + list(conn_args) + ["/CheckCanApplyConfigurationExtensions"]
        if extension:
            a += ["-Extension", f'"{extension}"']
        out_file = os.path.join(temp_dir, "check_log.txt")
        a += ["/Out", f'"{out_file}"', "/DisableStartupDialogs"]
        a += [quote_if_needed(x) for x in extra_args]
        plan = build_platform_launch(v8, a, "1cv8", secure)
        try:
            r = run_v8(v8, plan["arguments"])
        finally:
            remove_platform_launch(plan)
        lines = []
        if os.path.isfile(out_file):
            with open(out_file, encoding="utf-8-sig", errors="replace") as f:
                lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        return {"skipped": False, "reason": "", "exit": r.returncode, "lines": lines}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def apply_check_report(exe, conn_args, extension, extra_args, secure=False):
    """Проверить и напечатать. True, если платформа расширение не применит — вызывающий решает,
    поднимать ли код возврата (строгий режим)."""
    ac = run_apply_check(exe, conn_args, extension, extra_args, secure=secure)
    if ac["skipped"]:
        print(f"[note] applicability check skipped: {ac['reason']}")
        return False
    if ac["exit"] != 0 or ac["lines"]:
        print("[warning] applicability check reports problems; the extension may not be applied or may be applied partially:")
        for line in ac["lines"]:
            print(f"  {line}")
        return True
    return False


def apply_check_enabled(disabled):
    """Проверять ли применимость: -NoApplyCheck сильнее настройки проекта."""
    if disabled:
        return False
    pf = _sg_find_v8project(os.getcwd())
    if pf:
        try:
            with open(pf, encoding="utf-8-sig") as f:
                proj = json.load(f)
            if proj.get("extensionApplyCheck") is not None:
                return bool(proj.get("extensionApplyCheck"))
        except Exception:
            pass
    return True


def _local_child(el, local):
    if el is None:
        return None
    for c in list(el):
        if c.tag.split("}")[-1] == local:
            return c
    return None


def get_extension_sources(root):
    """-AllExtensions: один подкаталог = одно расширение; имя — из Configuration.xml."""
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError as e:
        print(f"Error: cannot read {root}: {e}")
        sys.exit(1)
    sources = []
    for entry in entries:
        if not entry.is_dir():
            continue
        cfg = os.path.join(entry.path, "Configuration.xml")
        if not os.path.isfile(cfg):
            print(f"Error: '{entry.name}' has no Configuration.xml; -AllExtensions expects one subdirectory per extension")
            print("  Use -Extension <name> for a single extension source.")
            sys.exit(1)
        try:
            root_el = ET.parse(cfg).getroot()
        except Exception as e:
            print(f"Error: cannot read {cfg}: {e}")
            sys.exit(1)
        name_el = _local_child(_local_child(_local_child(root_el, "Configuration"), "Properties"), "Name")
        name = (name_el.text or "").strip() if name_el is not None else ""
        if not name:
            print(f"Error: no extension Name in {cfg}")
            sys.exit(1)
        sources.append({"name": name, "dir": entry.path})
    sources.sort(key=lambda s: s["name"].lower())
    if not sources:
        print(f"Error: -AllExtensions expects one subdirectory per extension with Configuration.xml under {root}")
        print("  Pass a directory of extension subdirectories, or load them one by one with -Extension <name>.")
        sys.exit(1)
    counts = {}
    for s in sources:
        key = s["name"].lower()
        counts[key] = counts.get(key, 0) + 1
    dups = sorted(n for n, c in counts.items() if c > 1)
    if dups:
        print(f"Error: duplicate extension name(s): {', '.join(dups)}")
        sys.exit(1)
    return sources


def run_update_scope(v8path, conn_args, extension, extra_args, secure, temp_dir):
    """Отдельный /UpdateDBCfg: своя область расширения, свой /Out, свой /@-файл."""
    a = ["DESIGNER"] + list(conn_args) + ["/UpdateDBCfg"]
    if extension:
        a += ["-Extension", f'"{extension}"']
    out_file = os.path.join(temp_dir, "update_" + os.urandom(8).hex() + ".txt")
    a += ["/Out", f'"{out_file}"', "/DisableStartupDialogs"]
    a += [quote_if_needed(x) for x in extra_args]
    plan = build_platform_launch(v8path, a, "1cv8", secure)
    print(f"Running: 1cv8.exe {plan['display']}")
    if plan["command_file"]:
        print(f"Command: {plan['projection']}")
    try:
        r = run_v8(v8path, plan["arguments"])
    finally:
        remove_platform_launch(plan)
    if os.path.isfile(out_file):
        try:
            with open(out_file, encoding="utf-8-sig", errors="replace") as f:
                log = f.read()
            if log:
                print("--- Update log ---")
                print(log)
                print("--- End ---")
        except Exception:
            pass
    print_platform_output(r)
    return r.returncode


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
        description="Load 1C configuration from XML files",
        allow_abbrev=False,
    )
    parser.add_argument("-V8Path", default="", help="Path to 1cv8.exe or its bin directory")
    parser.add_argument("-InfoBasePath", default="", help="Path to file infobase")
    parser.add_argument("-InfoBaseServer", default="", help="1C server (for server infobase)")
    parser.add_argument("-InfoBaseRef", default="", help="Infobase name on server")
    parser.add_argument("-UserName", default="", help="1C user name")
    parser.add_argument("-Password", default="", help="1C user password")
    parser.add_argument("-RepositoryPath", default="")
    parser.add_argument("-RepositoryUser", default="")
    parser.add_argument("-RepositoryPassword", default="")
    parser.add_argument("-ConfigDir", required=True, help="Directory with XML configuration sources")
    parser.add_argument(
        "-Mode",
        default="",
        choices=["", "Full", "Partial"],
        help="Load mode (default: Full)",
    )
    parser.add_argument("-Files", default="", help="Comma-separated relative file paths (for Partial mode)")
    parser.add_argument("-ListFile", default="", help="Path to file list (alternative to -Files, for Partial mode)")
    parser.add_argument("-Extension", default="", help="Extension name to load")
    parser.add_argument("-AllExtensions", action="store_true", help="Load all extensions")
    parser.add_argument(
        "-Format",
        default="Hierarchical",
        choices=["Hierarchical", "Plain"],
        help="File format (default: Hierarchical)",
    )
    parser.add_argument("-UpdateDB", action="store_true", help="Also update database configuration after load")
    parser.add_argument(
        "-StrictLog",
        action="store_true",
        help="Treat silent rejection warnings in the log as errors (elevate exit code to 1)",
    )
    # Пропустить проверку применимости расширения после загрузки.
    parser.add_argument("-NoApplyCheck", action="store_true")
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
    args.ConfigDir = clean_path(args.ConfigDir, "-ConfigDir")
    args.ConfigDir = resolve_work_path(args.ConfigDir)
    args.ListFile = clean_path(args.ListFile, "-ListFile")
    args.ListFile = resolve_work_path(args.ListFile)

    # --- Resolve V8Path ---
    v8path = resolve_v8path(args.V8Path, args)

    engine = "ibcmd" if os.path.basename(v8path).lower().startswith("ibcmd") else "1cv8"

    # --- Resolve additional arguments for the selected engine ---
    arg_hints = {
        "/F": "-InfoBasePath",
        "/S": "-InfoBaseServer + -InfoBaseRef",
        "/N": "-UserName",
        "/P": "-Password",
        "--db-path": "-InfoBasePath",
        "--user": "-UserName",
        "--password": "-Password",
        "-Extension": "-Extension <имя>",
        "-AllExtensions": "-AllExtensions",
        "--extension": "-Extension <имя>",
    }
    extra_args = resolve_extra_args(engine, v8_extra, ibcmd_extra, arg_hints)

    # --- Validate connection ---
    try:
        reject_secret_user("-UserName", args.UserName)
        args.Password = resolve_secret(args.Password)
    except SecretError as e:
        print("Error: %s" % e)
        sys.exit(1)
    if engine == "ibcmd":
        if not args.InfoBasePath:
            print("Error: ibcmd supports file infobases only (use -InfoBasePath)")
            sys.exit(1)
    elif not args.InfoBasePath and (not args.InfoBaseServer or not args.InfoBaseRef):
        print("Error: specify -InfoBasePath or -InfoBaseServer + -InfoBaseRef")
        sys.exit(1)

    # --- Secure command line (opt-in, 1cv8 only) ---
    secure = secure_command_line_enabled(args)
    if secure and engine != "1cv8":
        print("Error: secureCommandLine is supported for 1cv8 only (ibcmd has no parameter-file mode)")
        sys.exit(1)

    # --- Validate config dir ---
    if not os.path.exists(args.ConfigDir):
        print(f"Error: config directory not found: {args.ConfigDir}")
        sys.exit(1)

    # --- Validate Partial mode ---
    # Перечислены файлы — загрузка частичная. Иначе список молча игнорировался бы, а умолчание
    # Full заменило бы всю конфигурацию базы.
    if args.Files or args.ListFile:
        if args.Mode == "Full":
            print("[note] перечислены файлы — загружаются только они; -Mode Full не применён")
        args.Mode = "Partial"
    if not args.Mode:
        args.Mode = "Full"
    if args.Mode == "Partial" and not args.Files and not args.ListFile:
        print("Error: -Files or -ListFile required for Partial mode")
        sys.exit(1)
    # Частями грузится одно расширение за раз: конфигуратор такое сочетание отвергает сам, а ibcmd
    # молча загрузил бы все расширения целиком, не глядя в список.
    if args.Mode == "Partial" and args.AllExtensions:
        print("Error: -AllExtensions cannot be combined with a partial load (-Files/-ListFile)")
        print("  Загружайте расширения по одному: -Extension <имя>, -ConfigDir — каталог этого расширения.")
        sys.exit(1)
    # Движки по-разному выбирают приоритет, если передать оба флага: ibcmd берёт
    # -AllExtensions, 1cv8 — -Extension. Неоднозначность отбиваем до платформы.
    if args.Extension and args.AllExtensions:
        print("Error: -Extension and -AllExtensions are mutually exclusive; pass one")
        sys.exit(1)
    extension_sources = []
    if args.AllExtensions:
        extension_sources = get_extension_sources(args.ConfigDir)

    # --- ibcmd branch (file infobase only; hierarchical full-directory import) ---
    if engine == "ibcmd":
        if args.Format == "Plain":
            print("Error: ibcmd config import supports hierarchical format only (use -Format Hierarchical or 1cv8)")
            sys.exit(1)
        if args.AllExtensions:
            # import all-extensions на проверенных сборках падает даже на точном
            # export→import round-trip; именованный импорт работает — грузим по одному.
            loop_dir = tempfile.mkdtemp(prefix="db_load_xml_")
            atexit.register(shutil.rmtree, loop_dir, ignore_errors=True)
            total = len(extension_sources)
            for i, src in enumerate(extension_sources, 1):
                staging = os.path.join(loop_dir, f"ext_{i}")
                os.makedirs(staging, exist_ok=True)
                arguments = ["infobase", "config", "import", f"--db-path={args.InfoBasePath}",
                             f"--extension={src['name']}", src["dir"]]
                if args.UserName:
                    arguments.append(f"--user={args.UserName}")
                if args.Password:
                    arguments.append(f"--password={args.Password}")
                arguments.append(f"--data={staging}")
                arguments.extend(extra_args)
                print(f"Loading extension '{src['name']}' ({i}/{total})...")
                print(f"Running: ibcmd {' '.join(format_args_for_display(arguments, engine))}")
                result = run_ibcmd([v8path] + arguments, bool(args.UserName))
                print_platform_output(result)
                if result.returncode != 0:
                    print(f"Error loading extension '{src['name']}' (code: {result.returncode}){describe_exit(result.returncode)}")
                    sys.exit(result.returncode)
            print(f"All extensions loaded successfully from: {args.ConfigDir}")
            exit_code = 0
            strict_apply_failed = False
            if args.UpdateDB:
                for i, src in enumerate(extension_sources, 1):
                    staging = os.path.join(loop_dir, f"ext_{i}")
                    apply_args = ["infobase", "config", "apply", f"--db-path={args.InfoBasePath}", "--force",
                                  f"--extension={src['name']}"]
                    if args.UserName:
                        apply_args.append(f"--user={args.UserName}")
                    if args.Password:
                        apply_args.append(f"--password={args.Password}")
                    apply_args.append(f"--data={staging}")
                    apply_args.extend(extra_args)
                    print(f"Updating extension '{src['name']}' ({i}/{total})...")
                    print(f"Running: ibcmd {' '.join(format_args_for_display(apply_args, engine))}")
                    ar = run_ibcmd([v8path] + apply_args, bool(args.UserName))
                    print_platform_output(ar)
                    if ar.returncode != 0:
                        print(f"Error updating extension '{src['name']}' (code: {ar.returncode}){describe_exit(ar.returncode)}")
                        sys.exit(ar.returncode)
                    print(f"Extension '{src['name']}' updated successfully")
                    if apply_check_enabled(args.NoApplyCheck):
                        ac_conn = ["/F", f'"{args.InfoBasePath}"']
                        if args.UserName:
                            ac_conn.append('/N' + quote_text(args.UserName))
                        if args.Password:
                            ac_conn.append('/P' + quote_text(args.Password))
                        # Strict-предупреждение не обрывает остальные расширения.
                        if apply_check_report(v8path, ac_conn, src["name"], [], secure=secure) and args.StrictLog:
                            strict_apply_failed = True
            elif apply_check_enabled(args.NoApplyCheck):
                ac_conn = ["/F", f'"{args.InfoBasePath}"']
                if args.UserName:
                    ac_conn.append('/N' + quote_text(args.UserName))
                if args.Password:
                    ac_conn.append('/P' + quote_text(args.Password))
                for src in extension_sources:
                    print(f"Checking extension '{src['name']}'...")
                    if apply_check_report(v8path, ac_conn, src["name"], [], secure=secure) and args.StrictLog:
                        strict_apply_failed = True
            if strict_apply_failed and exit_code == 0:
                print("[strict] applicability warnings were found; the exit code is 1")
                exit_code = 1
            sys.exit(exit_code)
        elif args.Mode == "Partial":
            # partial: import specific files (relative to ConfigDir)
            if args.ListFile:
                if not os.path.isfile(args.ListFile):
                    print(f"Error: list file not found: {args.ListFile}")
                    sys.exit(1)
                with open(args.ListFile, encoding="utf-8-sig") as f:
                    file_list = [ln.strip() for ln in f if ln.strip()]
            elif args.Files:
                file_list = [p.strip() for p in args.Files.split(",") if p.strip()]
            else:
                file_list = []
            if not file_list:
                print("Error: -Files or -ListFile required for partial import")
                sys.exit(1)
            print_whole_config_scope_hint(file_list, args.Extension)
            arguments = ["infobase", "config", "import", "files"] + file_list
            arguments += [f"--base-dir={args.ConfigDir}", f"--db-path={args.InfoBasePath}"]
            if args.Extension:
                arguments.append(f"--extension={args.Extension}")
        else:
            arguments = ["infobase", "config", "import", f"--db-path={args.InfoBasePath}"]
            if args.Extension:
                arguments.append(f"--extension={args.Extension}")
            arguments.append(args.ConfigDir)
        ib_data = tempfile.mkdtemp(prefix="ibcmd_data_")
        atexit.register(shutil.rmtree, ib_data, ignore_errors=True)
        if args.UserName:
            arguments.append(f"--user={args.UserName}")
        if args.Password:
            arguments.append(f"--password={args.Password}")
        arguments.append(f"--data={ib_data}")
        arguments.extend(extra_args)
        print(f"Running: ibcmd {' '.join(format_args_for_display(arguments, engine))}")
        result = run_ibcmd([v8path] + arguments, bool(args.UserName))
        if result.returncode != 0:
            print(f"Error loading configuration from files (code: {result.returncode}){describe_exit(result.returncode)}")
            sys.exit(result.returncode)
        print(f"Configuration loaded successfully from: {args.ConfigDir}")
        exit_code = 0
        if args.UpdateDB:
            apply_args = ["infobase", "config", "apply", f"--db-path={args.InfoBasePath}", "--force"]
            if args.Extension:
                apply_args.append(f"--extension={args.Extension}")
            if args.UserName:
                apply_args.append(f"--user={args.UserName}")
            if args.Password:
                apply_args.append(f"--password={args.Password}")
            apply_args.append(f"--data={ib_data}")
            apply_args.extend(extra_args)
            print(f"Running: ibcmd {' '.join(format_args_for_display(apply_args, engine))}")
            ar = run_ibcmd([v8path] + apply_args, bool(args.UserName))
            exit_code = ar.returncode
            if exit_code == 0:
                if args.Extension:
                    print(f"Extension '{args.Extension}' updated successfully")
                else:
                    print("Database configuration updated successfully")
            else:
                print(f"Error updating database configuration (code: {exit_code}){describe_exit(exit_code)}")
            print_platform_output(ar)
        # Проверку применимости умеет только 1cv8 — соединение для неё собираем в его форме.
        if (exit_code == 0 and (args.Extension or args.AllExtensions)
                and apply_check_enabled(args.NoApplyCheck)):
            ac_conn = ["/F", f'"{args.InfoBasePath}"']
            if args.UserName:
                ac_conn.append('/N' + quote_text(args.UserName))
            if args.Password:
                ac_conn.append('/P' + quote_text(args.Password))
            if apply_check_report(v8path, ac_conn, args.Extension, [], secure=secure) and args.StrictLog:
                exit_code = 1

        sys.exit(exit_code)

    # --- Temp dir ---
    temp_dir = os.path.join(tempfile.gettempdir(), f"db_load_xml_{random.randint(0, 999999)}")
    os.makedirs(temp_dir, exist_ok=True)

    try:
        # --- Build arguments ---
        # Аргументы соединения собираем отдельно: тем же набором пойдёт проверка применимости.
        conn_args = []

        if args.InfoBaseServer and args.InfoBaseRef:
            conn_args += ["/S", f'"{args.InfoBaseServer}/{args.InfoBaseRef}"']
        else:
            conn_args += ["/F", f'"{args.InfoBasePath}"']

        if args.UserName:
            conn_args.append('/N' + quote_text(args.UserName))
        if args.Password:
            conn_args.append('/P' + quote_text(args.Password))

        # База под хранилищем не примет НИ ОДНОЙ операции конфигуратора без этих реквизитов, а для
        # базы вне хранилища они безвредны — поэтому подставляем всегда, когда они известны.
        repo = resolve_repository_settings(args)
        try:
            reject_secret_user("-RepositoryUser", repo.get("user"))
            repo["password"] = resolve_secret(repo.get("password"))
        except SecretError as e:
            print("Error: %s" % e)
            sys.exit(1)
        conn_args.extend(repository_args(repo))

        arguments = ["DESIGNER"] + conn_args

        arguments += ["/LoadConfigFromFiles", f'"{args.ConfigDir}"']

        if args.Mode == "Full":
            print("Executing full configuration load...")
        else:
            print("Executing partial configuration load...")

            # Build list file
            if args.ListFile:
                if not os.path.isfile(args.ListFile):
                    print(f"Error: list file not found: {args.ListFile}")
                    sys.exit(1)
                with open(args.ListFile, encoding="utf-8-sig") as f:
                    raw_list = [ln.strip() for ln in f if ln.strip()]
            else:
                raw_list = [f.strip() for f in args.Files.split(",") if f.strip()]

            # Support-state service files are NOT partially loadable — exclude with a hint.
            support_re = re.compile(r"ParentConfigurations\.bin$|(^|[\\/])ConfigDumpInfo\.xml$")
            support_files = [x for x in raw_list if support_re.search(x)]
            file_list = [x for x in raw_list if not support_re.search(x)]
            if support_files:
                print("[ВНИМАНИЕ] Служебные файлы состояния поддержки исключены из частичной загрузки (частично не грузятся):")
                for sf in support_files:
                    print(f"  - {sf}")
                print("  Смена состояния поддержки применяется только полной загрузкой: -Mode Full.")
            if not file_list:
                print("Error: после исключения служебных файлов поддержки загружать нечего. Для смены поддержки используйте -Mode Full.")
                sys.exit(1)
            print_whole_config_scope_hint(file_list, args.Extension)
            generated_list_file = os.path.join(temp_dir, "load_list.txt")
            with open(generated_list_file, "w", encoding="utf-8-sig") as f:
                f.write("\n".join(file_list))
            print(f"Files to load: {len(file_list)}")
            for fl in file_list:
                print(f"  {fl}")

            arguments += ["-listFile", f'"{generated_list_file}"']
            arguments.append("-partial")
            arguments.append("-updateConfigDumpInfo")

        arguments += ["-Format", args.Format]

        # --- Extensions ---
        if args.Extension:
            arguments += ["-Extension", f'"{args.Extension}"']
        elif args.AllExtensions:
            arguments.append("-AllExtensions")

        # --- UpdateDB ---
        # Основная конфигурация остаётся на комбинированной строке (давно работающий путь).
        # Расширения обновляются отдельными запусками: -Extension в строке загрузки относится
        # к загрузке, а не к обновлению, и на новых платформах комбинированное обновление
        # расширения может молча не примениться.
        if args.UpdateDB and not args.Extension and not args.AllExtensions:
            arguments.append("/UpdateDBCfg")

        # --- Output ---
        out_file = os.path.join(temp_dir, "load_log.txt")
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

        # --- Read log ---
        log_content = ""
        if os.path.isfile(out_file):
            try:
                with open(out_file, "r", encoding="utf-8-sig") as f:
                    log_content = f.read()
            except Exception:
                log_content = ""

        # --- Scan log for silent rejections ---
        # Platform often writes load-time rejections into /Out but exits with code 0.
        # These patterns flag cases where metadata was dropped or rejected silently.
        silent_failures = find_silent_rejections(log_content)

        # --- Result ---
        # Default: mirror platform's verdict via exit code. Log content (including any
        # rejection warnings) is always printed to stdout for visibility. With -StrictLog,
        # elevate exit code to 1 when rejection patterns are found even if platform said 0.
        if exit_code == 0:
            print("Load completed successfully")
        else:
            print(f"Error loading configuration (code: {exit_code}){describe_exit(exit_code)}")

        if log_content:
            print("--- Log ---")
            print(log_content)
            print("--- End ---")

        print_platform_output(result)
        write_repository_hints(log_content)
        # Причину не называем: строки лога печатаются следом и говорят за себя, а класс проблемы
        # разный — от отброшенного свойства до нерабочей на этой платформе конфигурации. Подсказку
        # про -StrictLog не даём: загрузка уже выполнена, повторять её ради того же текста незачем.
        # Поток — stdout, как у PS1-порта: предупреждение относится к содержимому загрузки, а не к
        # отказу навыка, и при code 0 остаётся предупреждением. Раньше py писал его в stderr —
        # наблюдаемое поведение портов расходилось, и один кейс не мог проверить оба.
        # Только при успехе: при провале лог уже выведен целиком, а блок повторял бы его строки
        # под заголовком «reported success» — неправдой рядом с «Error … (code: N)».
        if exit_code == 0 and silent_failures:
            print(
                f"[warning] platform reported success, but the log contains "
                f"{len(silent_failures)} problem(s):"
            )
            for f in silent_failures:
                print(f"  {f}")
            if args.StrictLog:
                exit_code = 1

        # --- UpdateDB для расширений: отдельным запуском, своя область ---
        update_checked = False
        strict_apply_failed = False
        if exit_code == 0 and args.UpdateDB and (args.Extension or args.AllExtensions):
            scopes = [args.Extension] if args.Extension else [s["name"] for s in extension_sources]
            for i, scope in enumerate(scopes, 1):
                print(f"Updating extension '{scope}' ({i}/{len(scopes)})...")
                upd_exit = run_update_scope(v8path, conn_args, scope, extra_args, secure, temp_dir)
                if upd_exit != 0:
                    print(f"Error updating extension '{scope}' (code: {upd_exit}){describe_exit(upd_exit)}")
                    exit_code = upd_exit
                    break
                print(f"Extension '{scope}' updated successfully")
                if apply_check_enabled(args.NoApplyCheck):
                    update_checked = True
                    # Strict-предупреждение не обрывает остальные расширения.
                    if apply_check_report(v8path, conn_args, scope, extra_args, secure=secure) and args.StrictLog:
                        strict_apply_failed = True
            if strict_apply_failed and exit_code == 0:
                print("[strict] applicability warnings were found; the exit code is 1")
                exit_code = 1

        # Расширение могло загрузиться «успешно» и остаться неприменимым — спрашиваем платформу.
        # Scoped-обновления уже проверили каждое имя в цикле; здесь — только путь без -UpdateDB.
        if (not update_checked and exit_code == 0 and (args.Extension or args.AllExtensions)
                and apply_check_enabled(args.NoApplyCheck)):
            if args.AllExtensions:
                for src in extension_sources:
                    print(f"Checking extension '{src['name']}'...")
                    if apply_check_report(v8path, conn_args, src["name"], extra_args, secure=secure) and args.StrictLog:
                        strict_apply_failed = True
            elif args.Extension:
                if apply_check_report(v8path, conn_args, args.Extension, extra_args, secure=secure) and args.StrictLog:
                    strict_apply_failed = True
            if strict_apply_failed:
                print("[strict] applicability warnings were found; the exit code is 1")
                exit_code = 1

        sys.exit(exit_code)

    finally:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
