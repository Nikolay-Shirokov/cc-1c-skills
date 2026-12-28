#!/usr/bin/env python3
# template-remove v1.10 — Remove template from 1C object
# Source: https://github.com/Nikolay-Shirokov/cc-1c-skills

import argparse
import os
import re
import shutil
import sys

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


NSMAP = {"md": "http://v8.1c.ru/8.3/MDClasses"}


def _detect_xml_style(path):
    """Стиль существующего файла для round-trip-сохранения: BOM / EOL / регистр encoding /
    финальный перенос. None → файл новый (сохранить текущее поведение)."""
    try:
        raw = open(path, "rb").read()
    except OSError:
        return None
    bom = raw.startswith(b"\xef\xbb\xbf")
    body = raw[3:] if bom else raw
    crlf = b"\r\n" in body
    m = re.search(rb'encoding="([^"]+)"', body[:200])
    enc = m.group(1).decode("ascii") if m else "utf-8"
    final_nl = body.endswith(b"\n")
    return {"bom": bom, "crlf": crlf, "enc": enc, "final_nl": final_nl}


def _finalize_xml_bytes(xml_bytes, style):
    """Привести байты к стилю оригинала; для НОВОГО файла (style is None) — к канону
    выгрузки Конфигуратора: encoding="UTF-8", CRLF в разделителях, без перевода в конце."""
    enc_decl = style["enc"] if style else "UTF-8"
    xml_bytes = xml_bytes.replace(
        b"<?xml version='1.0' encoding='UTF-8'?>",
        b'<?xml version="1.0" encoding="' + enc_decl.encode("ascii") + b'"?>')
    # Канонизировать переносы к LF (убирает &#13; от \r в tail'ах)
    xml_bytes = (xml_bytes.replace(b"&#13;\n", b"\n").replace(b"&#13;", b"")
                 .replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
    # Финальный перенос — как в оригинале (новый файл → нет, канон #57)
    want_final_nl = style["final_nl"] if style else False
    xml_bytes = xml_bytes.rstrip(b"\n")
    if want_final_nl:
        xml_bytes += b"\n"
    # EOL — как в оригинале (новый файл → CRLF, канон #57)
    if (style["crlf"] if style else True):
        xml_bytes = xml_bytes.replace(b"\n", b"\r\n")
    return xml_bytes


def save_xml_with_bom(tree, path):
    """Save XML tree preserving the existing file's BOM/EOL/encoding-case/final-newline."""
    style = _detect_xml_style(path)
    xml_bytes = etree.tostring(tree, xml_declaration=True, encoding="UTF-8")
    xml_bytes = _finalize_xml_bytes(xml_bytes, style)
    with open(path, "wb") as f:
        if style is None or style["bom"]:
            f.write(b"\xef\xbb\xbf")
        f.write(xml_bytes)


def _long_path(path):
    if not os.path.exists(path):
        return ""
    return os.path.realpath(path)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Remove template from 1C object", allow_abbrev=False)
    parser.add_argument("-ObjectName", "-ProcessorName", required=True)
    parser.add_argument("-TemplateName", required=True)
    parser.add_argument("-SrcDir", default="src")
    parser.add_argument("-Force", action="store_true")
    args = ci_parse_args(parser)

    object_name = args.ObjectName
    template_name = args.TemplateName
    src_dir = args.SrcDir
    force = args.Force

    # --- Checks ---

    root_xml_path = os.path.join(src_dir, f"{object_name}.xml")
    if not os.path.exists(root_xml_path):
        print(f"Root object XML not found: {root_xml_path}", file=sys.stderr)
        sys.exit(1)

    processor_dir = os.path.join(src_dir, object_name)
    templates_dir = os.path.join(processor_dir, "Templates")
    template_meta_path = os.path.join(templates_dir, f"{template_name}.xml")
    template_dir = os.path.join(templates_dir, template_name)

    if not os.path.exists(template_meta_path):
        print(f"Template metadata not found: {template_meta_path}", file=sys.stderr)
        sys.exit(1)

    # Каноническое имя макета из метаданных (регистр аргумента может отличаться).
    parser_xml = etree.XMLParser(remove_blank_text=False)
    template_name_actual = template_name
    try:
        meta_tree = etree.parse(template_meta_path, parser_xml)
        for node in meta_tree.getroot().iter():
            if not isinstance(node.tag, str):
                continue
            if (etree.QName(node).localname == "Name" and node.getparent() is not None
                    and etree.QName(node.getparent()).localname == "Properties"):
                grand = node.getparent().getparent()
                if grand is not None and etree.QName(grand).localname == "Template" and (node.text or "").strip():
                    template_name_actual = node.text.strip()
                    break
    except Exception:
        pass

    # --- Load root XML: kind and object name ---

    root_xml_full = _long_path(root_xml_path) or os.path.abspath(root_xml_path)
    tree = etree.parse(root_xml_full, parser_xml)
    root = tree.getroot()

    type_node = None
    for c in root:
        if isinstance(c.tag, str):
            type_node = c
            break
    if type_node is None:
        print(f"Cannot determine object kind in {root_xml_path}", file=sys.stderr)
        sys.exit(1)
    md_type = etree.QName(type_node).localname
    name_node = type_node.find("md:Properties/md:Name", NSMAP)
    obj_meta_name = (name_node.text or "").strip() if name_node is not None else ""
    if not obj_meta_name:
        obj_meta_name = os.path.splitext(os.path.basename(root_xml_path))[0]
    template_ref = f"{md_type}.{obj_meta_name}.Template.{template_name_actual}"

    # --- Find references across the configuration ---

    config_dir = None
    probe = _long_path(src_dir) or os.path.abspath(src_dir)
    for _ in range(4):
        if not probe:
            break
        if os.path.exists(os.path.join(probe, "Configuration.xml")):
            config_dir = probe
            break
        parent_probe = os.path.dirname(probe)
        if parent_probe == probe:
            break
        probe = parent_probe

    template_meta_full = _long_path(template_meta_path)
    template_dir_full = _long_path(template_dir)

    references = []
    if config_dir:
        ref_pattern = re.compile(r"<([A-Za-z0-9_.]+)>" + re.escape(template_ref) + r"</")
        for dirpath, _dirnames, filenames in os.walk(config_dir):
            for fn in filenames:
                if not fn.lower().endswith(".xml"):
                    continue
                fp = os.path.join(dirpath, fn)
                if fp == root_xml_full or fp == template_meta_full:
                    continue
                if template_dir_full and (fp == template_dir_full or fp.startswith(template_dir_full + os.sep)):
                    continue
                rel = os.path.relpath(fp, config_dir)
                if rel == "ConfigDumpInfo.xml":
                    continue
                try:
                    with open(fp, "r", encoding="utf-8-sig") as f:
                        content = f.read()
                except OSError:
                    continue
                if template_ref not in content:
                    continue
                for m in ref_pattern.finditer(content):
                    references.append({"path": fp, "rel": rel, "tag": m.group(1)})

    # --- Plan (printed before any changes) ---

    print()
    print("--- Plan ---")
    if os.path.isdir(template_dir):
        files_in_template = []
        for dirpath, _dirnames, filenames in os.walk(template_dir):
            files_in_template.extend(os.path.join(dirpath, name) for name in filenames)
        files_in_template.sort()
        print(f"Delete directory: {template_dir} ({len(files_in_template)} file(s))")
        for file_path in files_in_template:
            print(f"  {file_path}")
    else:
        print(f"Delete directory: (not present) {template_dir}")
    print(f"Delete file: {template_meta_path}")
    print(f"Modify root XML: {root_xml_path}")
    has_child_registration = any(
        (node.text or "").strip().casefold() == template_name_actual.casefold()
        for node in root.findall(".//md:ChildObjects/md:Template", NSMAP)
    )
    if has_child_registration:
        print(f"  - remove <Template>{template_name_actual}</Template> from ChildObjects")
    main_dcs = root.find(".//md:MainDataCompositionSchema", NSMAP)
    if main_dcs is not None and main_dcs.text and re.search(rf"Template\.{re.escape(template_name_actual)}$", main_dcs.text):
        print(f"  - clear <MainDataCompositionSchema>{main_dcs.text}</MainDataCompositionSchema>")

    # --- References and gate ---

    print()
    print("--- References ---")
    if references:
        print(f"[WARN]  Found {len(references)} reference(s) to {template_ref}:")
        grouped = {}
        for r in references:
            grouped[(r["rel"], r["tag"])] = grouped.get((r["rel"], r["tag"]), 0) + 1
        for (rel, tag) in sorted(grouped):
            suffix = f" x{grouped[(rel, tag)]}" if grouped[(rel, tag)] > 1 else ""
            print(f"  [unresolved] {rel} — <{tag}>{suffix}")
        print()
        if not force:
            print(f"[BLOCKED] Removal stopped: {len(references)} reference(s) found. No changes made.")
            print("-Force would remove the template but would NOT fix the listed reference(s);")
            print("they would remain broken.")
            print("Rerun with -Force only after the user confirms this plan,")
            print("or if the user already approved it in this task.")
            sys.exit(1)
        print("[WARN]  -Force: external reference(s) will NOT be modified and will remain broken")
    elif not config_dir:
        print("[WARN]  Configuration root not found — references in other objects were not checked")
    else:
        print("[OK]    No references found")
    if config_dir:
        print("[INFO]  XML references only; BSL calls (e.g. ПолучитьМакет) are not scanned")
    print()

    # --- Delete files ---

    if os.path.isdir(template_dir):
        shutil.rmtree(template_dir)
        print(f"[OK] Deleted directory: {template_dir}")

    os.remove(template_meta_path)
    print(f"[OK] Deleted file: {template_meta_path}")

    # --- Modify root XML ---

    # Remove <Template>TemplateName</Template> from ChildObjects
    for node in root.findall(".//md:ChildObjects/md:Template", NSMAP):
        if node.text and node.text.strip().casefold() == template_name_actual.casefold():
            parent = node.getparent()
            prev = node.getprevious()
            if prev is not None:
                # Whitespace is in prev.tail
                if prev.tail and prev.tail.strip() == "":
                    prev.tail = ""
            else:
                # First child — whitespace is in parent.text
                if parent.text and parent.text.strip() == "":
                    parent.text = ""
            parent.remove(node)
            # Опустевший контейнер: text="" сериализуется парой <ChildObjects></ChildObjects>,
            # а нужен <ChildObjects/> — PS-порт через DOM даёт именно его.
            if len(parent) == 0 and not (parent.text or "").strip():
                parent.text = None
            break

    # Clear MainDataCompositionSchema if it pointed to this template
    if main_dcs is not None and main_dcs.text:
        if re.search(rf"Template\.{re.escape(template_name_actual)}$", main_dcs.text):
            main_dcs.text = ""
            print("[OK] Cleared <MainDataCompositionSchema>")

    # Save with BOM
    save_xml_with_bom(tree, root_xml_full)

    print(f"[OK] Template {template_name_actual} removed from {root_xml_path}")


if __name__ == "__main__":
    main()
