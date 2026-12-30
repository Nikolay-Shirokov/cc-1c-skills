#!/usr/bin/env python3
# epf-bsp-export v1.0 — Export BSP additional reports/data processors from the infobase
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
#
# Снимает слепок подключённых дополнительных отчётов и обработок (подсистема БСП)
# из информационной базы: манифест регистраций + XML-исходники каждой обработки.
# Повторная выгрузка в тот же каталог даёт diff — видно, что изменилось в базе.
# Пароль может быть ссылкой secret://provider/ref — навык разрешит её.

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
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

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(SCRIPT_DIR)
SOURCE_XML = os.path.join(SKILL_DIR, "src", "ВыгрузкаДополнительныхОбработок.xml")

def write_step(text):
    print("\n== " + text)

def fail(text, code=1):
    print("Ошибка: " + text)
    sys.exit(code)

# Скрипт соседнего навыка: навыки набора устанавливаются вместе в один каталог,
# поэтому epf-build/epf-dump лежат на два уровня выше scripts/ текущего навыка.
def find_sibling_script(skill_name, script_name):
    skills_root = os.path.dirname(SKILL_DIR)
    candidate = os.path.join(skills_root, skill_name, "scripts", script_name)
    return candidate if os.path.isfile(candidate) else None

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



# ---------------------------------------------------------------------------
# Проект, платформа, запуск
# ---------------------------------------------------------------------------

def read_project_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)

def resolve_project_connection(args):
    """Возвращает (project, infobase_path, server, ref, user, password) по проекту и прямым параметрам."""
    project = None
    project_file = os.path.join(args.ProjectDir, ".v8-project.json")
    if os.path.isfile(project_file):
        project = read_project_json(project_file)

    infobase_path = args.InfoBasePath
    server = args.InfoBaseServer
    ref = args.InfoBaseRef
    user = args.UserName or None
    password = args.Password or None

    if not infobase_path and not (server and ref):
        if not project:
            fail("нет .v8-project.json в %s и не заданы параметры подключения" % args.ProjectDir)
        wanted = args.Database or project.get("default")
        db = None
        for candidate in project.get("databases") or []:
            names = [candidate.get("id"), candidate.get("name")] + list(candidate.get("aliases") or [])
            if wanted in names:
                db = candidate
                break
        if db is None and not args.Database and project.get("databases"):
            db = project["databases"][0]
        if db is None:
            fail("база '%s' не найдена в %s" % (wanted, project_file))
        if db.get("type") == "file" or db.get("path"):
            infobase_path = db.get("path")
        else:
            server = db.get("server")
            ref = db.get("ref")
        if not user and db.get("user"):
            user = db.get("user")
        if not password and db.get("password"):
            password = db.get("password")
        local_file = os.path.join(args.ProjectDir, ".v8-project.local.json")
        if os.path.isfile(local_file):
            try:
                local = read_project_json(local_file)
                databases = local.get("databases")
                entry = None
                if isinstance(databases, list):
                    for item in databases:
                        if item.get("id") == db.get("id"):
                            entry = item
                            break
                elif isinstance(databases, dict):
                    entry = databases.get(db.get("id"))
                if entry:
                    if entry.get("user"):
                        user = entry.get("user")
                    if entry.get("password"):
                        password = entry.get("password")
            except Exception as e:
                print("Warning: не удалось прочитать %s : %s" % (local_file, e))

    return project, infobase_path, server, ref, user, password

def find_platform(v8path, project):
    if not v8path and project and project.get("v8path"):
        v8path = str(project["v8path"])
    if not v8path:
        candidates = []
        if os.name == "nt":
            for pattern in (r"C:\Program Files\1cv8\*\bin\1cv8.exe", r"C:\Program Files (x86)\1cv8\*\bin\1cv8.exe"):
                candidates.extend(glob.glob(pattern))
        else:
            # *nix-раскладка платформы: /opt/1cv8/<ver>/1cv8 (без .exe)
            candidates.extend(p for p in glob.glob("/opt/1cv8/*/1cv8") if os.path.isfile(p))
            candidates.extend(p for p in glob.glob("/opt/1cv8/*/bin/1cv8") if os.path.isfile(p))

        def version_key(path):
            m = re.search(r"(\d+\.\d+\.\d+\.\d+)", path)
            return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)

        candidates = sorted(set(candidates), key=version_key, reverse=True)
        if not candidates:
            fail("платформа 1С не найдена, укажите -V8Path")
        v8path = candidates[0]
    if os.path.isdir(v8path):
        v8path = os.path.join(v8path, "1cv8.exe" if os.name == "nt" else "1cv8")
    if not os.path.isfile(v8path):
        fail("не найден " + v8path)
    return v8path

def newest_mtime(root):
    newest = 0.0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            newest = max(newest, os.path.getmtime(os.path.join(dirpath, name)))
    return newest

def platform_version_of(v8path):
    # Версия извлекается из самого пути: штатные установки раскладывают платформу по каталогам
    # с номером версии. Без номера в пути все платформы делят каталог 'unknown' — в худшем случае
    # лишняя пересборка при переключении версии, на корректность не влияет.
    m = re.search(r'(\d+\.\d+\.\d+\.\d+)', v8path)
    return m.group(1) if m else 'unknown'


def build_exporter(v8path, epf_path):
    if not os.path.isfile(SOURCE_XML):
        fail("нет исходников экспортёра: " + SOURCE_XML)
    build_script = find_sibling_script("epf-build", "epf-build.py")
    if not build_script:
        fail("не найден навык epf-build рядом с набором навыков — установите полный набор или укажите готовый -EpfPath")
    os.makedirs(os.path.dirname(epf_path), exist_ok=True)
    # Экспортёр не содержит типизированных ссылок на метаданные, поэтому собирается без
    # подключения к целевой базе — на временной базе-заглушке, которую создаёт epf-build.
    rc = subprocess.call([sys.executable, build_script, "-V8Path", v8path,
                          "-SourceFile", SOURCE_XML, "-OutputFile", epf_path])
    if rc != 0 or not os.path.isfile(epf_path):
        fail("сборка экспортёра не удалась")

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(allow_abbrev=False,
        description="Выгрузка дополнительных отчётов и обработок БСП из базы 1С")
    parser.add_argument("-ProjectDir", dest="ProjectDir", default=os.getcwd())
    parser.add_argument("-Database", dest="Database")
    parser.add_argument("-TargetDir", dest="TargetDir")
    parser.add_argument("-V8Path", dest="V8Path")
    parser.add_argument("-InfoBasePath", dest="InfoBasePath")
    parser.add_argument("-InfoBaseServer", dest="InfoBaseServer")
    parser.add_argument("-InfoBaseRef", dest="InfoBaseRef")
    parser.add_argument("-UserName", dest="UserName")
    parser.add_argument("-Password", dest="Password")
    parser.add_argument("-EpfPath", dest="EpfPath")
    parser.add_argument("-Rebuild", dest="Rebuild", action="store_true")
    parser.add_argument("-AllPublications", dest="AllPublications", action="store_true")
    parser.add_argument("-NoFiles", dest="NoFiles", action="store_true")
    parser.add_argument("-SkipDump", dest="SkipDump", action="store_true")
    parser.add_argument("-KeepBinaries", dest="KeepBinaries", action="store_true")
    parser.add_argument("-Prune", dest="Prune", action="store_true")
    parser.add_argument("-TimeoutSec", dest="TimeoutSec", type=int, default=600)
    parser.add_argument("-KeepTemp", dest="KeepTemp", action="store_true")
    args = ci_parse_args(parser)

    args.ProjectDir = os.path.abspath(args.ProjectDir)
    project, infobase_path, server, ref, user, password = resolve_project_connection(args)

    # Секреты: ссылки secret:// разрешены только в пароле; имя пользователя — литерал.
    try:
        reject_secret_user("-UserName", user)
        password = resolve_secret(password)
    except SecretError as e:
        print("Ошибка: " + str(e))
        sys.exit(1)

    target_dir = args.TargetDir
    if not target_dir:
        processing_dir = str(project.get("processing")) if project and project.get("processing") else "processing"
        target_dir = os.path.join(args.ProjectDir, processing_dir, "addins")

    v8path = find_platform(args.V8Path, project)

    base_label = infobase_path if infobase_path else "%s/%s" % (server, ref)
    print("Проект:    " + args.ProjectDir)
    print("База:      %s (пользователь: %s)" % (base_label, user if user else "<не задан>"))
    print("Платформа: " + v8path)
    print("Результат: " + target_dir)

    # --- 1. Сборка экспортёра (во временный каталог, при устаревании) ---
    version = platform_version_of(v8path)
    build_root = os.path.join(tempfile.gettempdir(), "cc1c-epf-bsp", "export-" + version)
    epf_path = args.EpfPath or os.path.join(build_root, "ВыгрузкаДополнительныхОбработок.epf")

    src_dir = os.path.dirname(SOURCE_XML)
    stale = True
    if os.path.isfile(epf_path) and os.path.isfile(SOURCE_XML):
        stale = os.path.getmtime(epf_path) < newest_mtime(src_dir)

    if args.Rebuild or not os.path.isfile(epf_path) or stale:
        write_step("Сборка экспортёра")
        build_exporter(v8path, epf_path)
    else:
        print("\nЭкспортёр: " + epf_path)

    # --- 2. Запуск 1С в пакетном режиме ---
    write_step("Выгрузка из базы")
    temp_dir = os.path.join(tempfile.gettempdir(), "cc1c-epf-bsp",
                            "run-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(temp_dir, exist_ok=True)

    cparam = "OUT=" + temp_dir
    if args.AllPublications:
        cparam += ";ONLY_USED=0"
    if args.NoFiles:
        cparam += ";FILES=0"

    # Командная строка собирается вручную, как в PS-порте: кавычки-обрамления значений 1cv8
    # читает буквально, а экранирование list2cmdline («\\"») — нет. На Windows строка уходит
    # в CreateProcess как есть.
    if infobase_path:
        conn = '/F"%s"' % infobase_path
    else:
        conn = '/S"%s/%s"' % (server, ref)
    parts = ["ENTERPRISE", conn]
    if user:
        parts.append('/N"%s"' % user)
    if password:
        parts.append('/P"%s"' % password)
    parts.append('/Execute "%s"' % epf_path)
    parts.append('/C "%s"' % cparam)
    # /DisableUnsafeActionProtection обязателен: иначе открытие внешней обработки показывает
    # модальное предупреждение защиты от опасных действий, и пакетный запуск зависает.
    parts.append("/DisableStartupDialogs /DisableStartupMessages /DisableUnsafeActionProtection")
    argline = " ".join(parts)

    display = argline.replace(password, "***") if password else argline
    print("1cv8.exe " + display)
    try:
        if os.name == "nt":
            proc = subprocess.Popen('"%s" %s' % (v8path, argline))
        else:
            proc = subprocess.Popen([v8path, "ENTERPRISE"] + parts[1:])
    except OSError as e:
        fail("не удалось запустить 1С: " + str(e))
    try:
        proc.wait(timeout=args.TimeoutSec)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        fail("1С не завершилась за %d с. Проверьте, не ждёт ли сеанс диалога (лицензия, обновление, пароль)." % args.TimeoutSec)

    manifest_tmp = os.path.join(temp_dir, "manifest.json")
    error_tmp = os.path.join(temp_dir, "export-error.txt")
    if os.path.isfile(error_tmp):
        with open(error_tmp, "r", encoding="utf-8-sig") as f:
            print(f.read())
        fail("экспортёр сообщил об ошибке (см. выше)")
    if not os.path.isfile(manifest_tmp):
        fail("manifest.json не создан. Сеанс завершился без выгрузки: проверьте параметры подключения и права пользователя.")

    manifest = read_project_json(manifest_tmp)
    print("Конфигурация %s %s, элементов: %s" % (manifest.get("Конфигурация"),
                                               manifest.get("ВерсияКонфигурации"),
                                               manifest.get("Количество")))

    # --- 3. Манифест и протокол в целевой каталог ---
    write_step("Сохранение в " + target_dir)
    os.makedirs(target_dir, exist_ok=True)
    shutil.copyfile(manifest_tmp, os.path.join(target_dir, "manifest.json"))
    log_tmp = os.path.join(temp_dir, "export.log")
    if os.path.isfile(log_tmp):
        shutil.copyfile(log_tmp, os.path.join(target_dir, "export.log"))

    binaries = sorted(p for p in glob.glob(os.path.join(temp_dir, "*"))
                      if os.path.splitext(p)[1].lower() in (".epf", ".erf") and os.path.isfile(p))
    if args.KeepBinaries and binaries:
        bin_dir = os.path.join(target_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        for b in binaries:
            shutil.copyfile(b, os.path.join(bin_dir, os.path.basename(b)))
        print("Бинарники скопированы в " + bin_dir)

    # --- 4. Разборка в исходники ---
    conn_args = ["-V8Path", v8path]
    if infobase_path:
        conn_args += ["-InfoBasePath", infobase_path]
    else:
        conn_args += ["-InfoBaseServer", server, "-InfoBaseRef", ref]
    if user:
        conn_args += ["-UserName", user]
    if password:
        conn_args += ["-Password", password]

    dump_failed = []
    dumped_dirs = []
    if not args.SkipDump and not args.NoFiles:
        write_step("Разборка EPF/ERF в исходники")
        dump_script = find_sibling_script("epf-dump", "epf-dump.py")
        if not dump_script:
            fail("не найден навык epf-dump рядом с набором навыков — установите полный набор или запустите с -SkipDump")
        for b in binaries:
            name = os.path.splitext(os.path.basename(b))[0]
            out_dir = os.path.join(target_dir, name)
            dumped_dirs.append(name)
            print("-- " + os.path.basename(b))
            if os.path.isdir(out_dir):
                shutil.rmtree(out_dir)
            result = subprocess.run([sys.executable, dump_script] + conn_args +
                                    ["-InputFile", b, "-OutputDir", out_dir],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace")
            output = (result.stdout or "") + (result.stderr or "")
            lines = output.splitlines()
            for line in lines[-4:]:
                print(line.replace(password, "***") if password else line)
            if result.returncode != 0:
                dump_failed.append(os.path.basename(b))
                print("   не разобран")

    # --- 5. Устаревшие подкаталоги и git status ---
    if not args.SkipDump and not args.NoFiles and os.path.isdir(target_dir):
        for entry in sorted(os.listdir(target_dir)):
            full = os.path.join(target_dir, entry)
            if not os.path.isdir(full) or entry == "bin" or entry in dumped_dirs:
                continue
            if args.Prune:
                shutil.rmtree(full)
                print("Удалён устаревший каталог: " + entry)
            else:
                print("Устаревший каталог (нет в манифесте, удалите или запустите с -Prune): " + entry)

    if not args.KeepTemp:
        shutil.rmtree(temp_dir, ignore_errors=True)
    else:
        print("Временный каталог сохранён: " + temp_dir)

    target_full = os.path.abspath(target_dir)
    if shutil.which("git") and target_full.lower().startswith(args.ProjectDir.lower()):
        write_step("git status")
        result = subprocess.run(["git", "status", "--short", "--", target_full],
                                cwd=args.ProjectDir, capture_output=True,
                                text=True, encoding="utf-8", errors="replace")
        if result.returncode == 0:
            out = (result.stdout or "").strip()
            print(out if out else "изменений нет")

    if dump_failed:
        print("\nНе разобраны в исходники (%d): %s" % (len(dump_failed), ", ".join(dump_failed)))
        print("Разборка требует монопольного доступа конфигуратора к базе. Закройте конфигуратор и повторите,"
              " либо запустите с -KeepBinaries и разберите позже.")
        sys.exit(2)

    print("\nГотово.")
    sys.exit(0)

if __name__ == "__main__":
    main()
