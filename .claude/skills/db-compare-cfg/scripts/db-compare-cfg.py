#!/usr/bin/env python3
# db-compare-cfg v1.0 — Compare 1C configurations through Designer /CompareCfg
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

CONFIG_TYPES = ["MainConfiguration", "DBConfiguration", "VendorConfiguration",
                "ExtensionConfiguration", "ExtensionDBConfiguration",
                "ConfigurationRepository", "ExtensionConfigurationRepository", "File"]
NAME_TYPES = {"VendorConfiguration", "ExtensionConfiguration", "ExtensionDBConfiguration"}
VERSION_TYPES = {"ConfigurationRepository", "ExtensionConfigurationRepository"}
OWNED = {"/f", "/s", "/n", "/p", "/out", "/comparecfg", "/disablestartupdialogs", "/configurationrepositoryf", "/configurationrepositoryn", "/configurationrepositoryp", "-extension"}


def ci_parse_args(parser):
    argv = list(sys.argv[1:])
    names = {s.lower(): s for action in parser._actions for s in action.option_strings}
    for i, token in enumerate(argv):
        if token.startswith("-") and token.lower() in names:
            argv[i] = names[token.lower()]
    choices = {}
    for action in parser._actions:
        if action.choices:
            for option in action.option_strings:
                choices[option] = {str(v).lower(): v for v in action.choices}
    for i in range(len(argv) - 1):
        mapping = choices.get(argv[i])
        if mapping and argv[i + 1].lower() in mapping:
            argv[i + 1] = mapping[argv[i + 1].lower()]
    return parser.parse_args(argv)


def project_file():
    directory = os.path.abspath(os.getcwd())
    for _ in range(30):
        candidate = os.path.join(directory, ".v8-project.json")
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return None


def read_project():
    path = project_file()
    if not path:
        return None, None
    try:
        with open(path, encoding="utf-8-sig") as stream:
            return json.load(stream), path
    except Exception as exc:
        raise ValueError(f"cannot parse {path}: {exc}")


def clean_path(value, label):
    value = (value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    if os.name == "nt" and re.match(r"^[A-Za-z]:(?![\\/])", value):
        raise ValueError(f"{label} must be an absolute path, not drive-relative")
    if '"' in value:
        raise ValueError(f"{label} contains a quote character")
    return value


def full_path(value, base=None):
    if not value:
        return value
    absolute = bool(re.match(r"^([A-Za-z]:[\\/]|[\\/]{2})", value)) if os.name == "nt" else os.path.isabs(value)
    return os.path.abspath(value if absolute else os.path.join(base or os.getcwd(), value))


def same_path(left, right):
    return bool(left and right and os.path.normcase(os.path.abspath(left)).rstrip("\\/") ==
                os.path.normcase(os.path.abspath(right)).rstrip("\\/"))


def resolve_database(project, path, args):
    if not project or not path:
        return None
    root = os.path.dirname(path)
    for db in project.get("databases") or []:
        if args.InfoBasePath and db.get("path") and same_path(os.path.join(root, db["path"]), args.InfoBasePath):
            return db
        if args.InfoBaseServer and args.InfoBaseRef and db.get("server") and db.get("ref"):
            if db["server"].lower() == args.InfoBaseServer.lower() and db["ref"].lower() == args.InfoBaseRef.lower():
                return db
    return None



def resolve_repository(db, args, needs_repository, needs_extension_repository):
    record = None
    if args.Extension:
        for extension in (db or {}).get("extensions") or []:
            if (extension.get("name") or "").lower() == args.Extension.lower():
                record = extension.get("repository")
                break
        if needs_extension_repository and record is None:
            raise ValueError(f"repository settings for extension {args.Extension!r} not found in .v8-project.json")
    else:
        record = (db or {}).get("repository")
    record = record or {}
    path = args.RepositoryPath or record.get("path") or ""
    user = args.RepositoryUser or record.get("user") or ""
    password = args.RepositoryPassword or record.get("password") or ""
    if needs_extension_repository and not args.Extension:
        raise ValueError("-Extension is required when comparing ExtensionConfigurationRepository")
    if needs_repository and not path:
        raise ValueError("repository comparison requires -RepositoryPath or a repository.path entry in .v8-project.json")
    if user.startswith("secret://"):
        raise ValueError("-RepositoryUser must be a literal login; secret references are supported only for passwords")
    return {"path": path, "user": user, "password": resolve_password(password)}

def resolve_platform(explicit, project, db):
    path = explicit or (db or {}).get("v8path") or (project or {}).get("v8path") or ""
    if not path:
        patterns = ([r"C:\Program Files\1cv8\*\bin\1cv8.exe", r"C:\Program Files (x86)\1cv8\*\bin\1cv8.exe"]
                    if os.name == "nt" else ["/opt/1cv8/*/1cv8"])
        matches = [p for pattern in patterns for p in glob.glob(pattern)]
        if not matches:
            raise ValueError("1C executable not found. Specify -V8Path")
        def version_key(p):
            v = os.path.basename(os.path.dirname(os.path.dirname(p)))
            return [int(x) for x in re.findall(r"\d+", v)]
        path = max(matches, key=version_key)
        print(f"Auto-selected platform: {path}")
    if os.path.isdir(path):
        path = os.path.join(path, "1cv8.exe" if os.name == "nt" else "1cv8")
    if not os.path.isfile(path):
        raise ValueError(f"1C executable not found at {path}")
    if os.path.basename(path).lower().startswith("ibcmd"):
        raise ValueError("db-compare-cfg requires 1cv8.exe (Designer); ibcmd does not support /CompareCfg")
    return path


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


class SecretError(ValueError):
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

def resolve_password(value):
    return resolve_secret(value)


def secure_enabled(project, db):
    for owner, label in ((db, "databases[]"), (project, ".v8-project.json")):
        if owner is not None and "secureCommandLine" in owner:
            value = owner["secureCommandLine"]
            if isinstance(value, bool):
                return value
            raise ValueError(f"secureCommandLine in {label} must be a JSON boolean")
    return False


def quote_if_needed(value):
    return '"' + value + '"' if value and (" " in value or "\t" in value) and '"' not in value else value


def quote_text(value):
    return '"' + str(value).replace('"', '""') + '"'


def mask_args(args):
    out, hide = [], False
    for arg in args:
        if hide:
            out.append("***")
            hide = False
        elif arg.lower() in ("/p", "/n"):
            out.append(arg)
            hide = True
        elif arg.lower().startswith("/configurationrepositoryp"):
            out.append("/ConfigurationRepositoryP***")
        elif arg.lower().startswith("/configurationrepositoryn"):
            out.append("/ConfigurationRepositoryN***")
        elif arg[:2].lower() in ("/p", "/n"):
            out.append(arg[:2] + "***")
        else:
            out.append(arg)
    return out


def launch_plan(arguments, secure):
    display = " ".join(mask_args(arguments))
    if not secure:
        return {"args": arguments, "display": display, "file": None, "projection": None}
    line = " ".join(arguments)
    if any(c in line for c in ("\r", "\n", "\0")):
        raise ValueError("the platform command contains a line break or NUL")
    directory = tempfile.mkdtemp(prefix="1c_secure_", dir="/tmp" if os.name != "nt" else None)
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME", "")
            result = subprocess.run(["icacls", directory, "/inheritance:r", "/grant:r", user + ":F",
                                     "/remove:g", "*S-1-5-18", "*S-1-5-32-544", "*S-1-3-4"],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                raise RuntimeError("icacls failed")
            encoding = "mbcs"
        else:
            if not directory.isascii() or " " in directory:
                raise RuntimeError("the /@ path must be ASCII without spaces")
            encoding = "utf-8"
        command_file = os.path.join(directory, "command.txt")
        with open(command_file, "x", encoding=encoding) as stream:
            stream.write(line)
        with open(command_file, "r", encoding=encoding) as stream:
            if stream.read() != line:
                raise RuntimeError("read-back differs from command")
    except Exception as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise ValueError(f"cannot prepare secure /@ file: {exc}")
    token = '/@"' + command_file + '"' if os.name == "nt" else "/@" + command_file
    return {"args": [token], "display": token, "file": command_file, "projection": display}


def remove_launch(plan):
    if plan and plan.get("file"):
        shutil.rmtree(os.path.dirname(plan["file"]), ignore_errors=True)


def run_platform(exe, args):
    if os.name == "nt":
        command = '"' + exe + '" ' + " ".join(args)
    else:
        def strip_framing_quotes(value):
            if len(value) > 1 and value[0] == '"' and value[-1] == '"':
                return value[1:-1]
            if value.startswith("/") and value.endswith('"') and '"' in value[:-1]:
                index = value.index('"')
                return value[:index] + value[index + 1:-1]
            return value
        command = [exe] + [strip_framing_quotes(value) for value in args]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    proc.stdin.close()
    buffers = {proc.stdout: [], proc.stderr: []}
    def read_pipe(stream):
        while True:
            data = os.read(stream.fileno(), 65536)
            if not data:
                return
            buffers[stream].append(data)
    threads = [threading.Thread(target=read_pipe, args=(s,), daemon=True) for s in buffers]
    for thread in threads:
        thread.start()
    try:
        while True:
            try:
                code = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    deadline = time.monotonic() + 1
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    def decode(data):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("cp866", errors="replace")
    return code, decode(b"".join(buffers[proc.stdout])), decode(b"".join(buffers[proc.stderr]))


def validate_side(label, kind, name, file_path, version):
    if not kind:
        raise ValueError(f"specify -{label}ConfigurationType")
    if kind in NAME_TYPES and not name:
        raise ValueError(f"-{label}Name is required for {kind}")
    if kind in VERSION_TYPES and not version:
        raise ValueError(f"-{label}Version is required for {kind}")
    if kind == "File" and not file_path:
        raise ValueError(f"-{label}File is required when configuration type is File")
    if kind != "File" and file_path:
        raise ValueError(f"-{label}File is only valid when configuration type is File")
    if kind not in NAME_TYPES and name:
        raise ValueError(f"-{label}Name is not used with {kind}")
    if kind not in VERSION_TYPES and version:
        raise ValueError(f"-{label}Version is not used with {kind}")
    if file_path and not os.path.isfile(file_path):
        raise ValueError(f"-{label}File not found: {file_path}")


def add_side(arguments, label, kind, name, file_path, version):
    arguments += [f"-{label}ConfigurationType", kind]
    if kind == "File":
        arguments += [f"-{label}File", quote_if_needed(file_path)]
    elif kind in NAME_TYPES:
        arguments += [f"-{label}Name", quote_if_needed(name)]
    elif kind in VERSION_TYPES:
        arguments += [f"-{label}Version", quote_if_needed(version)]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Compare 1C configurations through Designer /CompareCfg", allow_abbrev=False)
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
    for label in ("First", "Second"):
        parser.add_argument(f"-{label}ConfigurationType", choices=CONFIG_TYPES)
        parser.add_argument(f"-{label}Name", default="")
        parser.add_argument(f"-{label}File", default="")
        parser.add_argument(f"-{label}Version", default="")
    parser.add_argument("-MappingRule", choices=["ByObjectNames", "ByObjectIDs"], default="")
    parser.add_argument("-Objects", default="", help="XML file listing objects to compare")
    parser.add_argument("-ReportType", choices=["Brief", "Full"], default="Full")
    parser.add_argument("-ReportFormat", choices=["txt", "mxl"], default="txt")
    parser.add_argument("-ReportFile", default="")
    parser.add_argument("-Mode", choices=["Summary", "Objects", "Full"], default="Summary")
    parser.add_argument("-IncludeChangedObjects", action="store_true")
    parser.add_argument("-IncludeDeletedObjects", action="store_true")
    parser.add_argument("-IncludeAddedObjects", action="store_true")
    parser.add_argument("-AdditionalV8Arguments", nargs="*", default=[])
    args = ci_parse_args(parser)

    temp_dir = None
    plan = None
    try:
        for key in ("V8Path", "InfoBasePath", "FirstFile", "SecondFile", "Objects", "ReportFile", "RepositoryPath"):
            setattr(args, key, clean_path(getattr(args, key), "-" + key))
        project, project_path = read_project()
        root = os.path.dirname(project_path) if project_path else os.getcwd()
        args.InfoBasePath = full_path(args.InfoBasePath, root)
        for key in ("FirstFile", "SecondFile", "Objects", "ReportFile"):
            setattr(args, key, full_path(getattr(args, key)))
        if args.InfoBasePath and (args.InfoBaseServer or args.InfoBaseRef):
            raise ValueError("specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef")
        if bool(args.InfoBaseServer) != bool(args.InfoBaseRef):
            raise ValueError("specify both -InfoBaseServer and -InfoBaseRef")
        if not args.InfoBasePath and not (args.InfoBaseServer and args.InfoBaseRef):
            raise ValueError("specify either -InfoBasePath or -InfoBaseServer + -InfoBaseRef")
        if args.InfoBasePath and not os.path.isfile(os.path.join(args.InfoBasePath, "1Cv8.1CD")):
            raise ValueError(f"information base not found at {args.InfoBasePath} (no 1Cv8.1CD)")
        for label in ("First", "Second"):
            validate_side(label, getattr(args, label + "ConfigurationType"), getattr(args, label + "Name"),
                          getattr(args, label + "File"), getattr(args, label + "Version"))
        if args.Objects and not os.path.isfile(args.Objects):
            raise ValueError(f"-Objects not found: {args.Objects}")
        for token in args.AdditionalV8Arguments:
            lowered = token.lower()
            if lowered.split("=", 1)[0] in OWNED or any(lowered.startswith(key) for key in OWNED):
                raise ValueError(f"AdditionalV8Arguments cannot override a parameter owned by the skill: {token}")

        db = resolve_database(project, project_path, args)
        if db is not None:
            if not args.UserName:
                args.UserName = db.get("user") or ""
            if not args.Password:
                args.Password = db.get("password") or ""
        needs_extension_repository = any(
            getattr(args, label + "ConfigurationType") == "ExtensionConfigurationRepository"
            for label in ("First", "Second")
        )
        needs_repository = needs_extension_repository or any(
            getattr(args, label + "ConfigurationType") == "ConfigurationRepository"
            for label in ("First", "Second")
        )
        repository = resolve_repository(db, args, needs_repository, needs_extension_repository)
        exe = resolve_platform(args.V8Path, project, db)
        secure = secure_enabled(project, db)
        if args.UserName.startswith("secret://"):
            raise ValueError("-UserName must be a literal login; secret references are supported only for -Password")
        args.Password = resolve_password(args.Password)

        if not args.ReportFile:
            ext = ".mxl" if args.ReportFormat == "mxl" else ".txt"
            fd, args.ReportFile = tempfile.mkstemp(prefix="1c_compare_cfg_", suffix=ext)
            os.close(fd)
            os.unlink(args.ReportFile)
        else:
            parent = os.path.dirname(args.ReportFile)
            if parent:
                os.makedirs(parent, exist_ok=True)
        for input_path in (args.FirstFile, args.SecondFile, args.Objects):
            if input_path and same_path(args.ReportFile, input_path):
                raise ValueError("-ReportFile must not overwrite -FirstFile, -SecondFile, or -Objects")
        if os.path.isfile(args.ReportFile):
            os.remove(args.ReportFile)

        command = ["DESIGNER"]
        if args.InfoBasePath:
            command += ["/F", quote_if_needed(args.InfoBasePath)]
        else:
            command += ["/S", quote_text(args.InfoBaseServer + "/" + args.InfoBaseRef)]
        if args.UserName:
            command.append("/N" + quote_text(args.UserName))
        if args.Password:
            command.append("/P" + quote_text(args.Password))
        if repository["path"]:
            command.append("/ConfigurationRepositoryF" + quote_text(repository["path"]))
            if repository["user"]:
                command.append("/ConfigurationRepositoryN" + quote_text(repository["user"]))
            if repository["password"]:
                command.append("/ConfigurationRepositoryP" + quote_text(repository["password"]))
        command += ["/DisableStartupDialogs", "/CompareCfg"]
        if args.Extension:
            command += ["-Extension", quote_if_needed(args.Extension)]
        for label in ("First", "Second"):
            add_side(command, label, getattr(args, label + "ConfigurationType"),
                     getattr(args, label + "Name"), getattr(args, label + "File"), getattr(args, label + "Version"))
        if args.MappingRule:
            command += ["-MappingRule", args.MappingRule]
        if args.Objects:
            command += ["-Objects", quote_if_needed(args.Objects)]
        command += ["-ReportType", args.ReportType, "-ReportFormat", args.ReportFormat,
                    "-ReportFile", quote_if_needed(args.ReportFile)]
        for name in ("IncludeChangedObjects", "IncludeDeletedObjects", "IncludeAddedObjects"):
            if getattr(args, name):
                command.append("-" + name)
        extra = (db or {}).get("v8args") or (project or {}).get("v8args") or []
        if isinstance(extra, str):
            extra = [extra]
        if not isinstance(extra, list) or not all(isinstance(v, str) for v in extra):
            raise ValueError("v8args in .v8-project.json must be a string or an array of strings")
        for token in extra:
            lowered = token.lower()
            if lowered.split("=", 1)[0] in OWNED or any(lowered.startswith(key) for key in OWNED):
                raise ValueError(f"project v8args cannot override a parameter owned by the skill: {token}")
        command.extend(quote_if_needed(v) for v in extra)
        command.extend(quote_if_needed(v) for v in args.AdditionalV8Arguments)

        temp_dir = tempfile.mkdtemp(prefix="db_compare_cfg_")
        log = os.path.join(temp_dir, "designer.log")
        command += ["/Out", quote_if_needed(log)]
        plan = launch_plan(command, secure)
        print("Running: 1cv8.exe " + plan["display"])
        if plan["file"]:
            print("Command: " + plan["projection"])
        code, stdout, stderr = run_platform(exe, plan["args"])
        if os.path.isfile(log):
            with open(log, encoding="utf-8-sig", errors="replace") as stream:
                log_text = stream.read().strip()
            if log_text:
                print("--- Log ---")
                print(log_text)
                print("--- End ---")
        output = (stdout + "\n" + stderr).strip()
        if output:
            print("--- Вывод платформы ---")
            print(output[-65536:])
            print("--- End ---")
        if code:
            print(f"Error: configuration comparison failed (code: {code})")
            sys.exit(code)
        if not os.path.isfile(args.ReportFile) or os.path.getsize(args.ReportFile) == 0:
            print("Error: Designer returned exit code 0 but did not create the comparison report")
            sys.exit(1)
        print("Configuration comparison completed successfully")
        print(f"Report: {args.ReportFile}")
        print(f"Format: {args.ReportFormat}; mode: {args.Mode.lower()}")
        print(f"Report size: {os.path.getsize(args.ReportFile)} bytes")
        print("Read the report file using the requested mode before presenting the comparison.")
        sys.exit(0)
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("Error: interrupted")
        sys.exit(130)
    finally:
        remove_launch(plan)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
