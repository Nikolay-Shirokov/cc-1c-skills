#!/usr/bin/env python3
# web-publish v1.19 — Publish 1C infobase via Apache (+_version_dir/_version_key: общий эталон db-семейства)
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

"""
Публикация информационной базы 1С через Apache HTTP Server.
Генерирует default.vrd и настраивает httpd.conf для веб-доступа
к информационной базе 1С. При необходимости скачивает portable Apache.
Идемпотентный — повторный вызов обновляет конфигурацию.
"""

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import sys
import tempfile
import time
import urllib.request
import zipfile

import psutil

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


def vrd_value(value):
    """The ib attribute is XML, and its value is also a 1C connection string."""
    if value is None:
        return ""
    v = str(value).replace('"', '""')
    return v.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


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


def _version_dir(p):
    """Version dir for both Windows (.../1cv8/<ver>/bin/1cv8.exe) and *nix (.../1cv8/<ver>/1cv8)."""
    parent = os.path.dirname(p)
    if os.path.basename(parent).lower() == "bin":
        parent = os.path.dirname(parent)
    return os.path.basename(parent)


def _version_key(p):
    """Numeric sort key from version dir name."""
    return [int(x) for x in re.findall(r"\d+", _version_dir(p))]


def get_our_httpd(httpd_exe_norm):
    """Filter httpd processes by our ApachePath."""
    result = []
    if not httpd_exe_norm:
        return result
    for p in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            if p.info['name'] and 'httpd' in p.info['name'].lower():
                if p.info['exe'] and os.path.normcase(os.path.normpath(p.info['exe'])) == httpd_exe_norm:
                    result.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return result


def get_all_httpd():
    """Get all httpd processes."""
    result = []
    for p in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            if p.info['name'] and 'httpd' in p.info['name'].lower():
                result.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return result


def check_port_in_use(port):
    """Check if a port is in use and return the owning PID, or None."""
    for conn in psutil.net_connections(kind='tcp'):
        if conn.laddr and conn.laddr.port == port and conn.status == 'LISTEN':
            return conn.pid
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

def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description='Publish 1C infobase via Apache', allow_abbrev=False)
    parser.add_argument('-V8Path', type=str, default='', help='Path to 1C platform bin directory (for wsap24.dll)')
    parser.add_argument('-InfoBasePath', type=str, default='', help='Path to file infobase')
    parser.add_argument('-InfoBaseServer', type=str, default='', help='1C server (for server infobase)')
    parser.add_argument('-InfoBaseRef', type=str, default='', help='Infobase name on server')
    parser.add_argument('-UserName', type=str, default='', help='1C user name')
    parser.add_argument('-Password', type=str, default='', help='1C password')
    parser.add_argument('-AppName', type=str, default='', help='Publication name (default: from infobase folder name)')
    parser.add_argument('-ApachePath', type=str, default='', help='Apache root (default: tools\\apache24)')
    parser.add_argument('-Port', type=int, default=8081, help='Port (default: 8081)')
    parser.add_argument('-Manual', action='store_true', help='Do not download Apache — only check and give instructions')
    args = ci_parse_args(parser)
    args.InfoBasePath = clean_path(args.InfoBasePath, "-InfoBasePath")
    args.InfoBasePath = resolve_infobase_path(args.InfoBasePath)

    # --- Resolve V8Path ---
    v8_path = args.V8Path
    if not v8_path:
        v8_path = _find_project_v8path(args)
    if not v8_path:
        candidates = (
            glob.glob(r'C:\Program Files\1cv8\*\bin\1cv8.exe')
            + glob.glob(r'C:\Program Files (x86)\1cv8\*\bin\1cv8.exe')
        )
        if candidates:
            best = max(candidates, key=_version_key)
            v8_path = os.path.dirname(best)
            ver = os.path.basename(os.path.dirname(v8_path))
            print(f'Auto-selected platform {ver}: {v8_path}')
        else:
            print('Error: платформа 1С не найдена. Укажите -V8Path')
            sys.exit(1)
    elif os.path.isfile(v8_path):
        v8_path = os.path.dirname(v8_path)

    # Validate wsap24.dll
    wsap_dll = os.path.join(v8_path, 'wsap24.dll')
    if not os.path.exists(wsap_dll):
        print(f'Error: wsap24.dll не найден в {v8_path}')
        sys.exit(1)

    # --- Validate connection ---
    if not args.InfoBasePath and (not args.InfoBaseServer or not args.InfoBaseRef):
        print('Error: укажите -InfoBasePath или -InfoBaseServer + -InfoBaseRef')
        sys.exit(1)

    # --- Resolve ApachePath ---
    apache_path = args.ApachePath
    if not apache_path:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(script_dir))))
        apache_path = os.path.join(project_root, 'tools', 'apache24')
    # Ensure absolute path (agent may pass relative like "tools/apache24")
    if not os.path.isabs(apache_path):
        apache_path = os.path.abspath(apache_path)

    port = args.Port

    # --- Check / Install Apache ---
    httpd_exe = os.path.join(apache_path, 'bin', 'httpd.exe')

    if not os.path.exists(httpd_exe):
        if args.Manual:
            print(f'Apache не найден: {apache_path}')
            print('')
            print('Установите Apache вручную:')
            print('  1. Скачайте Apache Lounge (x64) с https://www.apachelounge.com/download/')
            print(f'  2. Распакуйте содержимое Apache24\\ в: {apache_path}')
            print('  3. Запустите скрипт повторно')
            sys.exit(1)

        print('Apache не найден. Скачиваю...')
        tmp_zip = os.path.join(tempfile.gettempdir(), 'apache24.zip')
        tmp_dir = os.path.join(tempfile.gettempdir(), 'apache24_extract')

        try:
            # Parse Apache Lounge download page for latest Win64 zip URL
            download_page = 'https://www.apachelounge.com/download/'
            print(f'Определяю актуальную версию с {download_page} ...')
            req = urllib.request.Request(download_page, headers={
                'User-Agent': 'Mozilla/5.0',
            })
            with urllib.request.urlopen(req, timeout=30) as resp:
                html = resp.read().decode('utf-8', errors='replace')

            # Links are typically relative (/download/...), try that first
            m = re.search(r'(?i)href="(/download/[^"]*?httpd-[^"]*?Win64[^"]*?\.zip)"', html)
            if not m:
                m = re.search(r'(?i)href="(https://[^"]*?httpd-[^"]*?Win64[^"]*?\.zip)"', html)

            if m:
                zip_url = m.group(1)
                if zip_url.startswith('/'):
                    zip_url = f'https://www.apachelounge.com{zip_url}'
                print(f'Найдено: {zip_url}')
            else:
                print('Не удалось определить ссылку автоматически.')
                print(f'Скачайте вручную: {download_page}')
                sys.exit(1)

            urllib.request.urlretrieve(zip_url, tmp_zip)
        except SystemExit:
            raise
        except Exception as e:
            print(f'Error: не удалось скачать Apache: {e}')
            print('Скачайте вручную: https://www.apachelounge.com/download/')
            sys.exit(1)

        print('Распаковка...')
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)

        with zipfile.ZipFile(tmp_zip, 'r') as zf:
            zf.extractall(tmp_dir)

        # Move Apache24 contents up to ApachePath
        inner_dir = os.path.join(tmp_dir, 'Apache24')
        if not os.path.isdir(inner_dir):
            # Try to find Apache24 in nested folder
            found_inner = None
            for root, dirs, files in os.walk(tmp_dir):
                if 'Apache24' in dirs:
                    found_inner = os.path.join(root, 'Apache24')
                    break
            if found_inner:
                inner_dir = found_inner
            else:
                print('Error: каталог Apache24 не найден в архиве')
                sys.exit(1)

        os.makedirs(apache_path, exist_ok=True)
        # Copy contents of inner_dir to apache_path
        for item in os.listdir(inner_dir):
            src = os.path.join(inner_dir, item)
            dst = os.path.join(apache_path, item)
            if os.path.isdir(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

        # Cleanup
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except OSError:
            pass

        # Patch ServerRoot in httpd.conf
        conf_file = os.path.join(apache_path, 'conf', 'httpd.conf')
        if os.path.exists(conf_file):
            apache_path_fwd = apache_path.replace('\\', '/')
            with open(conf_file, 'r', encoding='utf-8-sig') as f:
                conf_content = f.read()
            conf_content = re.sub(
                r'(?m)^Define SRVROOT .*$',
                f'Define SRVROOT "{apache_path_fwd}"',
                conf_content,
            )
            with open(conf_file, 'w', encoding='utf-8') as f:
                f.write(conf_content)
            print(f'ServerRoot обновлён: {apache_path_fwd}')

        print(f'Apache установлен: {apache_path}')

    # --- Derive AppName ---
    app_name = args.AppName
    if not app_name:
        if args.InfoBasePath:
            app_name = re.sub(r'[^\w]', '', os.path.basename(args.InfoBasePath))
        else:
            app_name = re.sub(r'[^\w]', '', args.InfoBaseRef)
        app_name = app_name.lower()
    app_name = app_name.lower()

    if not app_name:
        print('Error: не удалось определить имя публикации. Укажите -AppName')
        sys.exit(1)

    print(f'Публикация: {app_name}')

    # --- Create publish directory ---
    publish_dir = os.path.join(apache_path, 'publish', app_name)
    os.makedirs(publish_dir, exist_ok=True)

    # --- Generate default.vrd ---
    vrd_path = os.path.join(publish_dir, 'default.vrd')

    ib_parts = []
    if args.InfoBaseServer and args.InfoBaseRef:
        ib_parts.append(f'Srvr=&quot;{vrd_value(args.InfoBaseServer)}&quot;')
        ib_parts.append(f'Ref=&quot;{vrd_value(args.InfoBaseRef)}&quot;')
    else:
        ib_parts.append(f'File=&quot;{vrd_value(args.InfoBasePath)}&quot;')
    try:
        reject_secret_user("-UserName", args.UserName)
        args.Password = resolve_secret(args.Password)
    except SecretError as e:
        print("Error: %s" % e)
        sys.exit(1)
    if args.UserName:
        ib_parts.append(f'Usr=&quot;{vrd_value(args.UserName)}&quot;')
    if args.Password:
        ib_parts.append(f'Pwd=&quot;{vrd_value(args.Password)}&quot;')
    ib_string = ';'.join(ib_parts) + ';'

    vrd_content = f'''<?xml version="1.0" encoding="UTF-8"?>
<point xmlns="http://v8.1c.ru/8.2/virtual-resource-system"
       xmlns:xs="http://www.w3.org/2001/XMLSchema"
       xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
       base="/{app_name}"
       ib="{ib_string}">
    <standardOdata enable="true"/>
    <ws pointEnableCommon="true" publishExtensionsByDefault="true"/>
    <httpServices publishByDefault="true" publishExtensionsByDefault="true"/>
</point>'''

    with open(vrd_path, 'wb') as f:
        f.write(b'\xef\xbb\xbf')
        f.write(vrd_content.encode('utf-8'))
    print(f'default.vrd: {vrd_path}')

    # --- Update httpd.conf ---
    conf_file = os.path.join(apache_path, 'conf', 'httpd.conf')
    if not os.path.exists(conf_file):
        print(f'Error: httpd.conf не найден: {conf_file}')
        sys.exit(1)

    with open(conf_file, 'r', encoding='utf-8-sig') as f:
        conf_content = f.read()

    apache_path_fwd = apache_path.replace('\\', '/')
    wsap_dll_fwd = wsap_dll.replace('\\', '/')
    publish_dir_fwd = publish_dir.replace('\\', '/')
    vrd_path_fwd = vrd_path.replace('\\', '/')

    # --- Global block (Listen + LoadModule) ---
    global_marker_start = '# --- 1C: global ---'
    global_marker_end = '# --- End: global ---'
    # Адреса привязки, вписанные в наш блок руками (Listen 127.0.0.1:port + Listen [::1]:port),
    # при перезаписи сохраняем все — меняется только порт
    listen_hosts = []
    global_pattern = re.escape(global_marker_start) + r'([\s\S]*?)' + re.escape(global_marker_end)
    m = re.search(global_pattern, conf_content)
    if m:
        for lm in re.finditer(r'(?mi)^[ \t]*Listen[ \t]+(?:(\[[^\]]+\]|[^\s:\[\]]+):)?(\d+)\b', m.group(1)):
            h = lm.group(1) or ''
            if h not in listen_hosts:
                listen_hosts.append(h)
    if not listen_hosts:
        listen_hosts = ['']
    listen_lines = '\n'.join(f'Listen {h}:{port}' if h else f'Listen {port}' for h in listen_hosts)
    # URL — по первому адресу; «все интерфейсы» → localhost
    first_host = listen_hosts[0]
    url_host = first_host if first_host and first_host not in ('0.0.0.0', '*', '[::]') else 'localhost'
    global_block = (
        f'{global_marker_start}\n'
        f'{listen_lines}\n'
        f'LoadModule _1cws_module "{wsap_dll_fwd}"\n'
        f'{global_marker_end}'
    )

    if re.search(re.escape(global_marker_start), conf_content):
        # Replace existing global block
        pattern = re.escape(global_marker_start) + r'[\s\S]*?' + re.escape(global_marker_end)
        conf_content = re.sub(pattern, global_block, conf_content)
    else:
        # Comment out default Listen to avoid port conflict
        conf_content = re.sub(r'(?mi)^([ \t]*Listen\b[^\r\n]*)', r'#\1  # commented by web-publish', conf_content)
        # Append global block
        conf_content = conf_content.rstrip() + '\n\n' + global_block + '\n'

    # --- Publication block ---
    pub_marker_start = f'# --- 1C Publication: {app_name} ---'
    pub_marker_end = f'# --- End: {app_name} ---'
    pub_block = (
        f'{pub_marker_start}\n'
        f'Alias "/{app_name}" "{publish_dir_fwd}"\n'
        f'<Directory "{publish_dir_fwd}">\n'
        f'    AllowOverride All\n'
        f'    Require all granted\n'
        f'    SetHandler 1c-application\n'
        f'    ManagedApplicationDescriptor "{vrd_path_fwd}"\n'
        f'</Directory>\n'
        f'{pub_marker_end}'
    )

    if re.search(re.escape(pub_marker_start), conf_content):
        # Replace existing publication block
        pattern = re.escape(pub_marker_start) + r'[\s\S]*?' + re.escape(pub_marker_end)
        conf_content = re.sub(pattern, pub_block, conf_content)
    else:
        # Append publication block
        conf_content = conf_content.rstrip() + '\n\n' + pub_block + '\n'

    with open(conf_file, 'w', encoding='utf-8') as f:
        f.write(conf_content)
    print('httpd.conf обновлён')

    # --- Normalize httpd_exe for process matching ---
    if os.path.exists(httpd_exe):
        httpd_exe_norm = os.path.normcase(os.path.normpath(os.path.realpath(httpd_exe)))
    else:
        httpd_exe_norm = os.path.normcase(os.path.normpath(httpd_exe))

    # --- Check port availability ---
    holder_pid = check_port_in_use(port)
    if holder_pid:
        our_proc = get_our_httpd(httpd_exe_norm)
        if not our_proc:
            # Port is held by someone else
            try:
                holder_proc = psutil.Process(holder_pid)
                holder_name = f'{holder_proc.name()} (PID: {holder_pid})'
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                holder_name = f'PID {holder_pid}'
            print(f'Error: порт {port} занят процессом {holder_name}')
            print('Укажите другой порт: -Port 9090')
            sys.exit(1)

    # --- Start Apache if not running ---
    httpd_proc = get_our_httpd(httpd_exe_norm)
    if httpd_proc:
        first_pid = httpd_proc[0].pid
        print(f'Apache уже запущен (PID: {first_pid})')
        print('Перезапуск для применения конфигурации...')
        for p in httpd_proc:
            try:
                p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        time.sleep(1)
    else:
        # Check if a foreign httpd holds the port
        foreign_httpd = get_all_httpd()
        if foreign_httpd:
            print(f'[WARN] Обнаружен сторонний Apache (PID: {foreign_httpd[0].pid})')
            print(f'       Наш Apache: {httpd_exe}')

    print('Запуск Apache...')
    subprocess.Popen(
        [httpd_exe],
        cwd=apache_path,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    time.sleep(2)

    httpd_check = get_our_httpd(httpd_exe_norm)
    if httpd_check:
        print(f'Apache запущен (PID: {httpd_check[0].pid})')
    else:
        print('Apache не удалось запустить')
        # Run config test for diagnostics
        try:
            result = subprocess.run(
                [httpd_exe, '-t'],
                capture_output=True,
                text=True,
                timeout=10,
            )
            test_output = (result.stdout + result.stderr).strip()
            if test_output:
                print('--- httpd -t ---')
                for line in test_output.splitlines():
                    print(f'  {line}')
        except Exception:
            pass
        error_log = os.path.join(apache_path, 'logs', 'error.log')
        if os.path.exists(error_log):
            print('--- error.log (последние 10 строк) ---')
            try:
                with open(error_log, 'r', encoding='utf-8-sig', errors='replace') as f:
                    all_lines = f.readlines()
                for line in all_lines[-10:]:
                    print(line.rstrip())
            except Exception:
                pass
        sys.exit(1)

    # --- Result ---
    print('')
    print('=== Публикация готова ===')
    print(f'URL:          http://{url_host}:{port}/{app_name}')
    print(f'OData:        http://{url_host}:{port}/{app_name}/odata/standard.odata')
    print(f'HTTP-сервисы: http://{url_host}:{port}/{app_name}/hs/<RootUrl>/...')
    print(f'Web-сервисы:  http://{url_host}:{port}/{app_name}/ws/<Имя>?wsdl')


if __name__ == '__main__':
    main()
