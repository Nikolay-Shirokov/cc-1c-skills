#!/usr/bin/env python3
# cfe-build v1.0 — Build 1C extension .cfe for a specific platform version
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
#
# Порт cfe-build.ps1. Собирает .cfe платформой, отличной от основной (прод на 8.5.1,
# разработка на 8.5.4): формат XML-выгрузки привязан к версии платформы, младшая не читает
# файлы старшей, поэтому исходники при необходимости даунгрейдятся в рабочую копию.
#
# Пайплайн:
#   1. Файловая ИБ (создаётся при отсутствии) + загрузка .cf основной конфы
#   2. Копия исходников расширения с пониженным version="X.Y" (если надо)
#   3. /LoadConfigFromFiles -Extension
#   4. /UpdateDBCfg
#   5. /DumpCfg -Extension -> .cfe

import argparse
import glob
import io
import os
import random
import re
import shutil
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


# Карта "платформа (первые 3 числа)" -> формат XML-сериализации.
# Дополнять по мере появления новых версий.
FORMAT_MAP = {
    "8.5.1": "2.21",
    "8.5.4": "2.22",
}


def fail(msg):
    # В stdout — паритет с ps1-мастером, где Write-Host всегда stdout (check-error-streams)
    print(f"Error: {msg}")
    sys.exit(1)


def read_log(path):
    """Текст /Out-лога платформы, если он есть. Пакетный 1cv8 в консоль не пишет ничего —
    причина отказа живёт только здесь."""
    if not os.path.isfile(path):
        return ""
    try:
        with io.open(path, encoding="utf-8-sig", errors="replace") as fh:
            return fh.read()
    except Exception:
        return ""


def invoke_designer(v8exe, temp_dir, arguments, what_for):
    """Запуск DESIGNER-пакетника с /Out в temp-лог. При ненулевом коде — лог и вывод наружу,
    выход с кодом платформы (как Invoke-Designer в ps1). Возвращает текст лога."""
    log_file = os.path.join(temp_dir, f"{what_for}.log")
    full = list(arguments) + ["/Out", f'"{log_file}"', "/DisableStartupDialogs"]
    print(f"Running: 1cv8.exe {' '.join(full)}")
    result = run_v8(v8exe, full)
    log = read_log(log_file)
    if result.returncode != 0:
        print(f"Error in {what_for} (exit {result.returncode})")
        if log.strip():
            print("--- Log ---")
            print(log.rstrip())
            print("--- End ---")
        print_platform_output(result)
        sys.exit(result.returncode)
    return log


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Build 1C extension .cfe for a specific platform version",
        allow_abbrev=False,
    )
    parser.add_argument("-ExtensionDir", required=True)
    parser.add_argument("-PlatformVersion", default="")
    parser.add_argument("-V8Path", default="")
    parser.add_argument("-ConfigFile", default="")
    parser.add_argument("-WorkBase", default="")
    parser.add_argument("-OutputFile", default="")
    parser.add_argument("-ExtensionName", default="")
    parser.add_argument("-FormatVersion", default="")
    parser.add_argument("-ForceConfig", action="store_true")
    args = ci_parse_args(parser)

    # --- Resolve extension dir ---
    ext_dir = os.path.abspath(args.ExtensionDir) if os.path.isdir(args.ExtensionDir) else ""
    if not ext_dir:
        fail("ExtensionDir not found")
    cfg_xml_path = os.path.join(ext_dir, "Configuration.xml")
    if not os.path.isfile(cfg_xml_path):
        fail(f"Configuration.xml not found in {ext_dir}")

    # --- Read name/version/format from Configuration.xml ---
    with io.open(cfg_xml_path, encoding="utf-8-sig", errors="replace") as fh:
        cfg_xml = fh.read()
    ext_name = args.ExtensionName
    if not ext_name:
        m = re.search(r"<Name>([^<]+)</Name>", cfg_xml)
        if not m:
            fail("Cannot read <Name> from Configuration.xml")
        ext_name = m.group(1)
    m = re.search(r"<Version>([^<]+)</Version>", cfg_xml)
    ext_version = m.group(1) if m else ""
    m = re.search(r'version="(2\.\d+)"', cfg_xml)
    src_format = m.group(1) if m else ""
    print(f"Extension: {ext_name} {ext_version} (source format: {src_format})")

    # --- Resolve platform ---
    v8path = args.V8Path
    if not v8path:
        if not args.PlatformVersion:
            fail("specify -PlatformVersion or -V8Path")
        candidates = sorted(
            glob.glob(os.path.join("C:\\Program Files\\1cv8", args.PlatformVersion + "*", "bin", "1cv8.exe")),
            reverse=True)
        if not candidates:
            fail(f"platform '{args.PlatformVersion}' not found under C:\\Program Files\\1cv8")
        v8path = candidates[0]
    elif os.path.isdir(v8path):
        v8path = os.path.join(v8path, "1cv8.exe")
    if not os.path.isfile(v8path):
        fail(f"1cv8.exe not found at {v8path}")
    # Вытащить "8.5.1" из пути "...1cv8\8.5.1.1529\bin\1cv8.exe"
    plat_prefix = ""
    m = re.search(r"1cv8[\\/](\d+\.\d+\.\d+)\.\d+[\\/]bin", v8path)
    if not m:
        m = re.search(r"1cv8[\\/](\d+\.\d+\.\d+)[\\/]bin", v8path)
    if m:
        plat_prefix = m.group(1)
    print(f"Platform: {v8path} (prefix: {plat_prefix})")

    # --- Target format ---
    format_version = args.FormatVersion
    if not format_version:
        if plat_prefix and plat_prefix in FORMAT_MAP:
            format_version = FORMAT_MAP[plat_prefix]
        else:
            format_version = src_format
            print(f"[warn] unknown platform prefix '{plat_prefix}' - assuming target format = source "
                  f"({src_format}). Override with -FormatVersion.")

    # --- Defaults ---
    work_base = args.WorkBase
    if not work_base:
        suffix = plat_prefix.replace(".", "") or "x"
        work_base = os.path.join(os.getcwd(), f"tmp/ib{suffix}")
    work_base = os.path.abspath(work_base)
    config_file = os.path.abspath(args.ConfigFile) if args.ConfigFile else ""
    output_file = args.OutputFile
    if not output_file:
        output_file = os.path.join(os.getcwd(), f"{ext_name}_{ext_version}.cfe")
    output_file = os.path.abspath(output_file)
    out_dir = os.path.dirname(output_file)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    temp_dir = tempfile.mkdtemp(prefix=f"cfe_build_{random.randint(0, 2**31)}_")

    try:
        # --- Work base ---
        base_exists = os.path.isfile(os.path.join(work_base, "1Cv8.1CD"))
        if not base_exists:
            print(f"Creating file infobase: {work_base}")
            run_v8(v8path, ["CREATEINFOBASE", f'File="{work_base}"'])
            if not os.path.isfile(os.path.join(work_base, "1Cv8.1CD")):
                fail(f"infobase was not created in {work_base}")

        if config_file and ((not base_exists) or args.ForceConfig):
            print(f"Loading main configuration: {config_file}")
            invoke_designer(v8path, temp_dir,
                            ["DESIGNER", "/F", f'"{work_base}"', "/LoadCfg", f'"{config_file}"'],
                            "load_cfg")
        elif (not base_exists) and (not config_file):
            fail("new work base needs -ConfigFile (main config .cf) for borrowed objects")
        else:
            print(f"Work base: {work_base} (config already loaded, use -ForceConfig to reload)")

        # --- Prepare sources (downgrade format if needed) ---
        src_dir = ext_dir
        if src_format and format_version and src_format != format_version:
            src_dir = os.path.join(work_base, "_extsrc")
            if os.path.isdir(src_dir):
                shutil.rmtree(src_dir)
            shutil.copytree(ext_dir, src_dir)
            for root, _dirs, files in os.walk(src_dir):
                for name in files:
                    if not name.lower().endswith(".xml"):
                        continue
                    p = os.path.join(root, name)
                    # newline="" — без трансляции: ps1-мастер (Get-Content -Raw) сохраняет
                    # CRLF исходников как есть, текстовый режим по умолчанию схлопывает их в LF
                    with io.open(p, encoding="utf-8-sig", errors="replace", newline="") as fh:
                        text = fh.read()
                    text = text.replace(f'version="{src_format}"', f'version="{format_version}"')
                    with io.open(p, "w", encoding="utf-8-sig", newline="") as fh:
                        fh.write(text)
            print(f"Sources copied to {src_dir} with format downgraded {src_format} -> {format_version}")
        else:
            print(f"Source format {src_format} matches target - loading as-is")

        # --- Load extension ---
        print(f"Loading extension '{ext_name}'...")
        load_log = invoke_designer(v8path, temp_dir,
                                   ["DESIGNER", "/F", f'"{work_base}"', "/LoadConfigFromFiles", f'"{src_dir}"',
                                    "-Format", "Hierarchical", "-Extension", f'"{ext_name}"'],
                                   "load_ext")
        dropped = len(re.findall("Неверное свойство", load_log))
        if dropped > 0:
            print(f"[info] {dropped} propert(ies) unknown to this platform were dropped "
                  "(expected when downgrading) - safe")

        # --- Update DB ---
        print("Updating database configuration...")
        invoke_designer(v8path, temp_dir,
                        ["DESIGNER", "/F", f'"{work_base}"', "/UpdateDBCfg"],
                        "update_db")

        # --- Dump .cfe ---
        print("Dumping .cfe...")
        invoke_designer(v8path, temp_dir,
                        ["DESIGNER", "/F", f'"{work_base}"', "/DumpCfg", f'"{output_file}"',
                         "-Extension", f'"{ext_name}"'],
                        "dump_cfe")

        if os.path.isfile(output_file):
            size = os.path.getsize(output_file)
            print(f"\nDone: {output_file} ({size} bytes)")
            print(f"Built with: {v8path}")
        else:
            fail("output file was not created")

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
