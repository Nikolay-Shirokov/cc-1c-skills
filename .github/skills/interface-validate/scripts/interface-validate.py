#!/usr/bin/env python3
# interface-validate v1.9 — Validate 1C CommandInterface.xml structure
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
"""Validates CommandInterface.xml sections, command references, order, duplicates."""
import sys, os, argparse, re
from lxml import etree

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


NS_CI  = 'http://v8.1c.ru/8.3/xcf/extrnprops'
NS_XR  = 'http://v8.1c.ru/8.3/xcf/readable'
NS_XSI = 'http://www.w3.org/2001/XMLSchema-instance'
NS_XS  = 'http://www.w3.org/2001/XMLSchema'

NS = {
    'ci':  NS_CI,
    'xr':  NS_XR,
    'xsi': NS_XSI,
    'xs':  NS_XS,
}

VALID_SECTIONS = [
    'CommandsVisibility', 'CommandsPlacement', 'CommandsOrder',
    'SubsystemsOrder', 'GroupsOrder'
]

STD_CMD_PATTERN   = re.compile(r'^[A-Za-z]+\.[^\s\.]+\.StandardCommand\.\w+$')
CUSTOM_CMD_PATTERN = re.compile(r'^[A-Za-z]+\.[^\s\.]+\.Command\.\w+$')
COMMON_CMD_PATTERN = re.compile(r'^CommonCommand\.\w+$')
UUID_CMD_PATTERN   = re.compile(
    r'^0:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)


class Reporter:
    def __init__(self, max_errors, detailed=False):
        self.errors = 0
        self.warnings = 0
        self.ok_count = 0
        self.stopped = False
        self.max_errors = max_errors
        self.detailed = detailed
        self.lines = []

    def out(self, msg=''):
        self.lines.append(msg)

    def ok(self, msg):
        self.ok_count += 1
        if self.detailed:
            self.lines.append(f'[OK]    {msg}')

    def error(self, msg):
        self.errors += 1
        self.lines.append(f'[ERROR] {msg}')
        if self.errors >= self.max_errors:
            self.stopped = True

    def warn(self, msg):
        self.warnings += 1
        self.lines.append(f'[WARN]  {msg}')

    def text(self):
        return '\r\n'.join(self.lines) + '\r\n'


def find_duplicates(items):
    seen = {}
    dupes = []
    for item in items:
        seen[item] = seen.get(item, 0) + 1
    for item, count in seen.items():
        if count > 1 and item not in dupes:
            dupes.append(item)
    return dupes


# Штамп версии формата — атрибут version КОРНЕВОГО элемента файла. Копия общего эталона (семья
# root_version, авторитет — meta-validate).
def root_version(xml_path):
    if not os.path.isfile(xml_path):
        return None
    with open(xml_path, "rb") as f:
        head = f.read(4096).decode("utf-8", errors="ignore")
    m = re.search(r'<[A-Za-z_][\w.:-]*(\s[^>]*)?/?>', head)
    if not m:
        return None
    v = re.search(r'(?:^|\s)version="([^"]*)"', m.group(1) or "")
    if v:
        return v.group(1)
    return None


# Чужой файл → подсказка правильного валидатора. Общий эталон (семья foreign_validator_hint);
# тело копируется во все *-validate без изменений. Возвращает None, если корень не распознан
# или неоднозначен (Configuration без маркеров или с обоими наборами).
def foreign_validator_hint(root, path=None):
    """Возвращает подсказку валидатора для чужого корня или None."""
    if root is None or not isinstance(root.tag, str):
        return None
    md_ns = "http://v8.1c.ru/8.3/MDClasses"
    mx_ns = "http://v8.1c.ru/8.2/data/spreadsheet"
    mx_doc_ns = "http://v8.1c.ru/spreadsheet/document"
    type_hints = {
        "externaldataprocessor": ("an external data processor", "epf-validate"),
        "externalreport": ("an external report", "erf-validate"),
        "subsystem": ("a subsystem", "subsystem-validate"),
        "xdtopackage": ("an XDTO package", "xdto-validate"),
    }
    root_hints = {
        "form": ("a managed form", "form-validate"),
        "rights": ("a role", "role-validate"),
        "commandinterface": ("a command interface", "interface-validate"),
        "datacompositionschema": ("a data composition schema", "skd-validate"),
    }
    q = etree.QName(root.tag)
    root_name = q.localname
    root_ns = q.namespace or ""
    family = None
    skill = None
    if root_name.lower() == "metadataobject" and root_ns == md_ns:
        type_nodes = []
        for c in root:
            if isinstance(c.tag, str) and (etree.QName(c.tag).namespace or "") == md_ns:
                type_nodes.append(c)
        if len(type_nodes) != 1:
            return None
        tn = etree.QName(type_nodes[0].tag).localname.lower()
        if tn == "configuration":
            props = None
            for c in type_nodes[0]:
                if isinstance(c.tag, str) and etree.QName(c.tag).localname == "Properties" and (etree.QName(c.tag).namespace or "") == md_ns:
                    props = c
                    break
            has_ext = False
            has_base = False
            if props is not None:
                for p in props:
                    if not isinstance(p.tag, str):
                        continue
                    ln = etree.QName(p.tag).localname
                    if ln in ("ObjectBelonging", "ConfigurationExtensionPurpose"):
                        has_ext = True
                    if ln in ("CompatibilityMode", "DataLockControlMode", "ObjectAutonumerationMode"):
                        has_base = True
            if has_ext and not has_base:
                family = "a configuration extension root"
                skill = "cfe-validate"
            elif has_base and not has_ext:
                family = "a configuration root"
                skill = "cf-validate"
            else:
                return None
        elif tn in type_hints:
            family, skill = type_hints[tn]
        else:
            family, skill = "a metadata object", "meta-validate"
    elif (root_name == "document" and root_ns == mx_ns) or (root_name == "SpreadsheetDocument" and root_ns == mx_doc_ns):
        family, skill = "a spreadsheet document", "mxl-validate"
    elif root_name.lower() in root_hints:
        family, skill = root_hints[root_name.lower()]
    else:
        return None
    invoke = f'use /{skill} "{path}"' if path else f'use /{skill}'
    return {
        "family": family,
        "skill": skill,
        "error": f"1. Wrong validator: this is {family} — {invoke}",
        "warning": f"1. Wrong validator: this is {family} — {invoke}; only the basic structure was checked here",
    }


# Корень автономной внешней обработки/отчёта. Копия общего эталона (семья is_external_root,
# авторитет — cf-edit).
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


# Якорь выгрузки: корень автономной EPF/ERF либо Configuration.xml, ближайший вверх. Копия общего
# эталона (семья find_dump_anchor, авторитет — meta-validate).
def find_dump_anchor(start_dir):
    d = start_dir
    for _ in range(15):
        if not d:
            break
        if _sg_is_external_root(d + ".xml"):
            return d + ".xml"
        cfg = os.path.join(d, "Configuration.xml")
        if os.path.exists(cfg):
            return cfg
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return None


# Владелец тела X/Ext/<файл>.xml — дескриптор X.xml рядом с каталогом X; у тел конфигурации —
# Configuration.xml. Копия общего эталона (семья ext_body_owner, авторитет — form-validate).
def ext_body_owner(body_path):
    ext_dir = os.path.dirname(body_path)
    if os.path.basename(ext_dir) != "Ext":
        return None
    obj_dir = os.path.dirname(ext_dir)
    if os.path.isfile(obj_dir + ".xml"):
        return obj_dir + ".xml"
    cfg = os.path.join(obj_dir, "Configuration.xml")
    if os.path.isfile(cfg):
        return cfg
    return None


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description='Validate 1C CommandInterface.xml structure', allow_abbrev=False
    )
    parser.add_argument('-CIPath', '-Path', dest='CIPath', required=True)
    parser.add_argument('-Detailed', action='store_true')
    parser.add_argument('-MaxErrors', dest='MaxErrors', type=int, default=30)
    parser.add_argument('-OutFile', dest='OutFile', default='')
    args = ci_parse_args(parser)

    ci_path = args.CIPath
    detailed = args.Detailed
    max_errors = args.MaxErrors
    out_file = args.OutFile

    # --- Resolve path ---
    if not os.path.isabs(ci_path):
        ci_path = os.path.join(os.getcwd(), ci_path)

    # A: Directory → Ext/CommandInterface.xml
    if os.path.isdir(ci_path):
        ci_path = os.path.join(ci_path, 'Ext', 'CommandInterface.xml')
    # B1: Missing Ext/
    if not os.path.exists(ci_path):
        fn = os.path.basename(ci_path)
        if fn == 'CommandInterface.xml':
            c = os.path.join(os.path.dirname(ci_path), 'Ext', fn)
            if os.path.exists(c):
                ci_path = c

    if not os.path.exists(ci_path):
        print(f'[ERROR] File not found: {ci_path}')
        sys.exit(1)

    resolved_path = os.path.abspath(ci_path)

    # --- Derive context name from path ---
    context_name = ''
    parts = re.split(r'[/\\]', resolved_path)
    for i in range(len(parts)):
        if parts[i] == 'Subsystems' and (i + 1) < len(parts):
            context_name = parts[i + 1]
    if not context_name:
        context_name = 'Root'

    r = Reporter(max_errors, detailed)
    all_command_names = []

    r.out(f'=== Validation: CommandInterface ({context_name}) ===')
    r.out('')

    # --- 1. XML well-formedness + root structure ---
    xml_doc = None
    try:
        xml_parser = etree.XMLParser(remove_blank_text=False)
        xml_doc = etree.parse(resolved_path, xml_parser)
    except etree.XMLSyntaxError as e:
        r.error(f'1. XML parse error: {e}')
        r.stopped = True

    root = None
    if not r.stopped:
        root = xml_doc.getroot()
        root_local = etree.QName(root.tag).localname

        foreign_hint = foreign_validator_hint(root, resolved_path)
        if foreign_hint is not None and foreign_hint["skill"] != "interface-validate":
            r.error(foreign_hint["error"])
            checks = r.ok_count + r.errors + r.warnings
            r.out('')
            r.out(f"=== Result: {r.errors} errors, {r.warnings} warnings ({checks} checks) ===")
            result = '\r\n'.join(r.lines) + '\r\n'
            print(result, end='')
            if out_file:
                if not os.path.isabs(out_file):
                    out_file = os.path.join(os.getcwd(), out_file)
                with open(out_file, 'w', encoding='utf-8-sig', newline='') as f:
                    f.write(result)
                print(f'Written to: {out_file}')
            sys.exit(1)

        if root_local != 'CommandInterface':
            r.error(f'1. Root element: expected <CommandInterface>, got <{root_local}>')
            r.stopped = True
        else:
            ns_uri = etree.QName(root.tag).namespace or ''
            version = root.get('version', '')
            expected_ns = NS_CI
            if ns_uri != expected_ns:
                r.error(f'1. Root namespace: expected {expected_ns}, got {ns_uri}')
            elif not version:
                r.warn('1. Root structure: CommandInterface, namespace valid, but no version attribute')
            else:
                r.ok(f'1. Root structure: CommandInterface, version {version}, namespace valid')

    # --- 2. Valid child elements ---
    found_sections = []
    if not r.stopped:
        invalid_elements = []
        for child in root:
            if not isinstance(child.tag, str):
                continue
            local_name = etree.QName(child.tag).localname
            if local_name in VALID_SECTIONS:
                found_sections.append(local_name)
            else:
                invalid_elements.append(local_name)
        if len(invalid_elements) > 0:
            r.error(f'2. Invalid child elements: {", ".join(invalid_elements)}')
        else:
            r.ok(f'2. Child elements: {len(found_sections)} valid sections')

    # --- 3. Section order ---
    if not r.stopped:
        order_ok = True
        last_idx = -1
        for sec in found_sections:
            idx = VALID_SECTIONS.index(sec) if sec in VALID_SECTIONS else -1
            if idx < last_idx:
                r.error(f"3. Section order: '{sec}' appears after a later section (expected: CommandsVisibility -> CommandsPlacement -> CommandsOrder -> SubsystemsOrder -> GroupsOrder)")
                order_ok = False
                break
            last_idx = idx
        if order_ok:
            r.ok('3. Section order: correct')

    # --- 4. No duplicate sections ---
    if not r.stopped:
        dupes = find_duplicates(found_sections)
        if dupes:
            r.error(f'4. Duplicate sections: {", ".join(dupes)}')
        else:
            r.ok('4. No duplicate sections')

    # --- 5. CommandsVisibility ---
    vis_names = []
    if not r.stopped:
        vis_section = root.find(f'{{{NS_CI}}}CommandsVisibility')
        if vis_section is not None:
            vis_ok = True
            vis_count = 0
            for cmd in vis_section:
                if not isinstance(cmd.tag, str):
                    continue
                vis_count += 1
                cmd_name = cmd.get('name', '')
                if not cmd_name:
                    r.error("5. CommandsVisibility: Command element without 'name' attribute")
                    vis_ok = False
                    continue
                vis_names.append(cmd_name)
                all_command_names.append(cmd_name)
                visibility = cmd.find(f'{{{NS_CI}}}Visibility')
                if visibility is None:
                    r.error(f'5. CommandsVisibility[{cmd_name}]: missing <Visibility>')
                    vis_ok = False
                    continue
                common = visibility.find(f'{{{NS_XR}}}Common')
                if common is None:
                    r.error(f'5. CommandsVisibility[{cmd_name}]: missing <xr:Common>')
                    vis_ok = False
                    continue
                val = (common.text or '').strip()
                if val not in ('true', 'false'):
                    r.error(f"5. CommandsVisibility[{cmd_name}]: xr:Common='{val}' (expected true/false)")
                    vis_ok = False
            if vis_ok:
                r.ok(f'5. CommandsVisibility: {vis_count} entries, all valid')
        # CommandsVisibility not present — no check needed

    # --- 6. CommandsVisibility duplicates ---
    if not r.stopped:
        if len(vis_names) > 0:
            dupes = find_duplicates(vis_names)
            if dupes:
                r.warn(f'6. CommandsVisibility: duplicates: {", ".join(dupes)}')
            else:
                r.ok('6. CommandsVisibility: no duplicates')

    # --- 7. CommandsPlacement ---
    if not r.stopped:
        plc_section = root.find(f'{{{NS_CI}}}CommandsPlacement')
        if plc_section is not None:
            plc_ok = True
            plc_count = 0
            for cmd in plc_section:
                if not isinstance(cmd.tag, str):
                    continue
                plc_count += 1
                cmd_name = cmd.get('name', '')
                if not cmd_name:
                    r.error("7. CommandsPlacement: Command without 'name' attribute")
                    plc_ok = False
                    continue
                all_command_names.append(cmd_name)
                grp_el = cmd.find(f'{{{NS_CI}}}CommandGroup')
                if grp_el is None or not (grp_el.text or '').strip():
                    r.error(f'7. CommandsPlacement[{cmd_name}]: missing or empty <CommandGroup>')
                    plc_ok = False
                    continue
                placement_el = cmd.find(f'{{{NS_CI}}}Placement')
                if placement_el is None:
                    r.error(f'7. CommandsPlacement[{cmd_name}]: missing <Placement>')
                    plc_ok = False
                elif (placement_el.text or '').strip() != 'Auto':
                    r.warn(f"7. CommandsPlacement[{cmd_name}]: Placement='{(placement_el.text or '').strip()}' (expected Auto)")
            if plc_ok:
                r.ok(f'7. CommandsPlacement: {plc_count} entries, all valid')
        # CommandsPlacement not present — no check needed

    # --- 8. CommandsOrder ---
    if not r.stopped:
        ord_section = root.find(f'{{{NS_CI}}}CommandsOrder')
        if ord_section is not None:
            ord_ok = True
            ord_count = 0
            for cmd in ord_section:
                if not isinstance(cmd.tag, str):
                    continue
                ord_count += 1
                cmd_name = cmd.get('name', '')
                if not cmd_name:
                    r.error("8. CommandsOrder: Command without 'name' attribute")
                    ord_ok = False
                    continue
                all_command_names.append(cmd_name)
                grp_el = cmd.find(f'{{{NS_CI}}}CommandGroup')
                if grp_el is None or not (grp_el.text or '').strip():
                    r.error(f'8. CommandsOrder[{cmd_name}]: missing or empty <CommandGroup>')
                    ord_ok = False
            if ord_ok:
                r.ok(f'8. CommandsOrder: {ord_count} entries, all valid')
        # CommandsOrder not present — no check needed

    # --- 9. SubsystemsOrder format ---
    sub_names = []
    if not r.stopped:
        sub_section = root.find(f'{{{NS_CI}}}SubsystemsOrder')
        if sub_section is not None:
            sub_ok = True
            sub_count = 0
            for sub_el in sub_section:
                if not isinstance(sub_el.tag, str):
                    continue
                sub_count += 1
                text = (sub_el.text or '').strip()
                sub_names.append(text)
                if not text:
                    r.error('9. SubsystemsOrder: empty <Subsystem> element')
                    sub_ok = False
                elif not text.startswith('Subsystem.'):
                    r.error(f"9. SubsystemsOrder: '{text}' - expected format Subsystem.X...")
                    sub_ok = False
            if sub_ok:
                r.ok(f'9. SubsystemsOrder: {sub_count} entries, all valid format')
        # SubsystemsOrder not present — no check needed

    # --- 10. SubsystemsOrder duplicates ---
    if not r.stopped:
        if len(sub_names) > 0:
            dupes = find_duplicates(sub_names)
            if dupes:
                r.warn(f'10. SubsystemsOrder: duplicates: {", ".join(dupes)}')
            else:
                r.ok('10. SubsystemsOrder: no duplicates')

    # --- 11. GroupsOrder entries ---
    grp_names = []
    if not r.stopped:
        grp_section = root.find(f'{{{NS_CI}}}GroupsOrder')
        if grp_section is not None:
            grp_ok = True
            grp_count = 0
            for grp in grp_section:
                if not isinstance(grp.tag, str):
                    continue
                grp_count += 1
                text = (grp.text or '').strip()
                grp_names.append(text)
                if not text:
                    r.error('11. GroupsOrder: empty <Group> element')
                    grp_ok = False
            if grp_ok:
                r.ok(f'11. GroupsOrder: {grp_count} entries, all valid')
        # GroupsOrder not present — no check needed

    # --- 12. GroupsOrder duplicates ---
    if not r.stopped:
        if len(grp_names) > 0:
            dupes = find_duplicates(grp_names)
            if dupes:
                r.warn(f'12. GroupsOrder: duplicates: {", ".join(dupes)}')
            else:
                r.ok('12. GroupsOrder: no duplicates')

    # --- 13. Command reference format ---
    if not r.stopped:
        if len(all_command_names) > 0:
            bad_refs = []
            for ref in all_command_names:
                if STD_CMD_PATTERN.match(ref):
                    continue
                if CUSTOM_CMD_PATTERN.match(ref):
                    continue
                if COMMON_CMD_PATTERN.match(ref):
                    continue
                if UUID_CMD_PATTERN.match(ref):
                    continue
                bad_refs.append(ref)
            if len(bad_refs) == 0:
                r.ok(f'13. Command reference format: all {len(all_command_names)} valid')
            else:
                shown = bad_refs[:5]
                suffix = ' ...' if len(bad_refs) > 5 else ''
                r.warn(f'13. Command reference format: {len(bad_refs)} unrecognized: {", ".join(shown)}{suffix}')

    # --- 14. Format version: как у владельца (подсистемы или конфигурации); сверка с выгрузкой ---
    # Командный интерфейс и его владелец — дескриптор подсистемы или Configuration.xml — платформа
    # загружает только в одной версии формата: «Версия формата загружаемого файла … отличается от версии
    # формата ранее загруженных файлов». С остальной выгрузкой владелец может расходиться — платформа
    # такое грузит, это лишь неоднородность выгрузки (типично после мержа веток, выгруженных разными
    # платформами).
    if not r.stopped and version:
        owner_path = ext_body_owner(resolved_path)
        owner_ver = root_version(owner_path) if owner_path else None
        dump_anchor = find_dump_anchor(os.path.dirname(resolved_path))
        dump_ver = root_version(dump_anchor) if dump_anchor else None
        if owner_ver and version != owner_ver:
            r.error(f'14. Format version {version} differs from its owner {os.path.basename(owner_path)} '
                    f'({owner_ver}) — the platform refuses to load parts of one object in different formats')
        elif dump_ver and version != dump_ver:
            r.warn(f'14. Format version {version} differs from the dump ({dump_ver}) — the platform loads it, '
                   'but the dump is no longer uniform (typical after merging branches dumped by different platforms)')
        elif owner_ver or dump_ver:
            r.ok(f'14. Format version: {version}, matches the owner and the dump')

    # --- Finalize ---
    checks = r.ok_count + r.errors + r.warnings
    if r.errors == 0 and r.warnings == 0 and not detailed:
        result = f'=== Validation OK: CommandInterface ({context_name}) ({checks} checks) ==='
    else:
        r.out('')
        if r.stopped and r.errors >= r.max_errors:
            r.out(f'Stopped after {r.max_errors} errors. Fix and re-run.')
        r.out(f'=== Result: {r.errors} errors, {r.warnings} warnings ({checks} checks) ===')
        result = '\r\n'.join(r.lines) + '\r\n'

    print(result, end='')

    if out_file:
        if not os.path.isabs(out_file):
            out_file = os.path.join(os.getcwd(), out_file)
        with open(out_file, 'w', encoding='utf-8-sig', newline='') as f:
            f.write(result)
        print(f'Written to: {out_file}')

    sys.exit(1 if r.errors > 0 else 0)


if __name__ == '__main__':
    main()
