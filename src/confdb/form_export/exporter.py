"""Преобразование дерева управляемой формы в читаемую процедуру."""

import json
import re
from collections import Counter

from .names import EVENTS, PROPS
from .schema import (
    BY_TAG,
    COLLECTIONS,
    DEFAULTS,
    FIRST_KIND,
    IMPLICIT,
    KINDS,
    SERVICES,
    ordering,
    services,
)
from .syntax import quote
from .typespec import describe
from .values import value_code
from .xmlio import NAMESPACES, VERSION, FormError, compact, read_form


def raw(meta, child):
    meta.setdefault("xml", []).append(compact(child))


def read_services(node, meta):
    """Типовые меню и подсказки восстанавливаются по имени и номеру владельца."""
    handled = set()
    custom = []
    for template in services(node.tag, node.get("name", "")):
        tag = template.tag
        actual = node.find(tag)
        if actual is None:
            meta.setdefault("omit", []).append(tag)
            continue
        handled.add(actual)
        ids, names = {}, {}
        originals = [x for x in actual.iter() if "id" in x.attrib]
        skeleton = [x for x in template.iter() if "id" in x.attrib]
        for src, dst in zip(originals, skeleton):
            offset = dst.get("id")
            ident = str(int(node.get("id", "0")) + int(offset))
            if src.get("id") != ident:
                ids[offset] = src.get("id")
            if src.get("name") != dst.get("name"):
                names[offset] = src.get("name", "")
            dst.set("id", src.get("id"))
            dst.set("name", src.get("name", ""))
        if compact(actual) != compact(template):
            if tag in SERVICES and "id" in actual.attrib:
                custom.append(actual)
            else:
                meta.setdefault("omit", []).append(tag)
                raw(meta, actual)
                continue
        for key, diff in (("ids", ids), ("names", names)):
            if diff:
                meta.setdefault(key, {}).update(diff)
    return handled, custom


def read_properties(node, var, skip):
    meta, lines = {}, []
    if node.tag == "Form":
        header = {**NAMESPACES, "version": VERSION}
        counts = Counter(
            n.get("id") for n in node.iter() if n.tag in BY_TAG or n.tag in SERVICES
        )
        repeats = {k: v for k, v in counts.items() if k and v > 1}
        if repeats:
            meta["repeatedIds"] = repeats
        # В отдельных выгрузках встречаются одноимённые группы с разными ID.
        seen = {}
        for group in node.iter("ChildItems"):
            for item in group:
                name = item.get("name", "").casefold()
                if name in seen:
                    meta.setdefault("repeatedNames", {}).setdefault(
                        name, [seen[name]]
                    ).append(item.get("id"))
                seen[name] = item.get("id")
        for key in header.keys() | node.attrib.keys():
            if node.get(key) != header.get(key):
                meta.setdefault("header", {})[key] = node.get(key)
    else:
        extra = {k: v for k, v in node.attrib.items() if k not in ("name", "id")}
        if extra:
            meta["attrs"] = extra
    tags = [p.tag for p in node]
    if tags != sorted(tags, key=ordering(node.tag)):
        meta["order"] = tags
    handled, custom = read_services(node, meta)
    implicit = IMPLICIT.get(node.tag, {})
    table_filter = node.tag == "Table" and node.findtext("DataPath")
    if table_filter and "RowFilter" not in tags:
        meta.setdefault("omit", []).append("RowFilter")
    for key in implicit:
        if key not in tags:
            meta.setdefault("omit", []).append(key)
    counts = Counter(tags)
    title = node.find("Title")
    for prop in node:
        tag = prop.tag
        if prop in handled or tag in skip:
            continue
        if (
            tag == "ToolTip"
            and title is not None
            and counts[tag] == counts["Title"] == 1
            and not title.attrib
            and not prop.attrib
            and len(title)
            and compact(title)
            .replace("<Title>", "<ToolTip>", 1)
            .replace("</Title>", "</ToolTip>")
            == compact(prop)
        ):
            meta["copyTitle"] = True
            continue
        if (
            table_filter
            and tag == "RowFilter"
            and prop.attrib == {"xsi:nil": "true"}
            and not len(prop)
            and not prop.text
        ):
            continue
        if (
            tag == "Events"
            and not prop.attrib
            and len(prop)
            and all(
                e.tag == "Event" and set(e.attrib) == {"name"} and not len(e)
                for e in prop
            )
        ):
            for event in prop:
                name = event.get("name")
                event_name = EVENTS.get(name, name)
                lines.append(
                    f"{var}.УстановитьДействие({quote(event_name)}, {quote(event.text or '')});"
                )
            continue
        if tag not in PROPS or counts[tag] != 1:
            raw(meta, prop)
            continue
        if not len(prop) and not prop.attrib and prop.text is not None:
            if implicit.get(tag) == prop.text:
                continue
            if DEFAULTS.get(tag) == prop.text:
                meta.setdefault("defaults", []).append(tag)
                continue
        value = value_code(node.tag, prop)
        if value is None:
            raw(meta, prop)
        else:
            name = "Вид" if node.tag == "Button" and tag == "Type" else PROPS[tag]
            lines.append(f"{var}.{name} = {value};")
    return meta, lines, custom


class Writer:
    def __init__(self, code_only):
        self.code_only = code_only
        self.lines = []
        self.data = []
        self.used = {"форма", "реквизиты", "реквизит", "команда", "параметр"}

    def variable(self, base, name):
        clean = re.sub(r"\W", "_", name)
        stem = clean if clean.casefold().startswith(base.casefold()) else base + clean
        result = stem
        i = 1
        while result.casefold() in self.used:
            i += 1
            result = stem + str(i)
        self.used.add(result.casefold())
        return result

    def hint(self, node, meta):
        if self.code_only:
            return ""
        parts = []
        if "id" in node.attrib:
            if "\n" in node.get("id") or "\r" in node.get("id"):
                raise FormError("Перенос строки в идентификаторе формы")
            parts.append("@id " + node.get("id"))
        if meta:
            self.data.append(meta)
            parts.append(f"@x {len(self.data)}")
        return " // " + " ".join(parts) if parts else ""

    def block(self, lines, level=1):
        self.lines.append("")
        self.lines.extend("\t" * level + line for line in lines)

    def type_code(self, node):
        return describe(node.find("Type"))

    def objects(self, node, var, decl, level=1, kind=None):
        skip = set()
        collections = []
        slots = {}
        if node.tag == "Form":
            collections.extend(["Attributes", "Commands", "Parameters"])
        if node.tag == "Attribute":
            collections.append("Columns")
        if node.tag in BY_TAG or node.tag in SERVICES or node.tag == "Form":
            collections.append("ChildItems")
        children = {}
        for tag in collections:
            group = node.find(tag)
            if group is None or group.attrib or not len(group):
                continue
            skip.add(tag)
            items = []
            for pos, el in enumerate(group):
                known = (
                    el.tag in BY_TAG
                    if tag == "ChildItems"
                    else el.tag == COLLECTIONS[tag]
                )
                if (
                    known
                    and el.get("name")
                    and (self.code_only or "id" in el.attrib or el.tag == "Parameter")
                ):
                    items.append(el)
                else:
                    slots.setdefault(tag, []).append([pos, compact(el)])
            children[tag] = items
        if node.tag in ("Attribute", "Parameter", "Column"):
            typ = self.type_code(node)
            if typ:
                skip.add("Type")
            decl = decl.replace("{type}", typ or "Неопределено")
        meta, props, custom = read_properties(node, var, skip)
        if slots:
            meta["slots"] = slots
        if node.tag == "Form":
            self.lines.extend(["&НаСервере", decl + self.hint(node, meta)])
            if props:
                self.block(props)
        else:
            short = node.tag in ("Attribute", "Column") and not props
            if short:
                decl = (
                    "Реквизиты.Добавить(" + decl.removeprefix("Реквизит = ")[:-1] + ");"
                )
            lines = [decl + self.hint(node, meta)]
            if kind and FIRST_KIND[kind] != node.tag:
                enum, _, tags = KINDS[kind]
                lines.append(f"{var}.Вид = {enum}.{tags[node.tag]};")
            lines.extend(props)
            if node.tag in ("Attribute", "Column") and not short:
                lines.append("Реквизиты.Добавить(Реквизит);")
            if short:
                self.lines.append("\t" * level + lines[0])
            else:
                self.block(lines, level)
        if children.get("Attributes"):
            self.block(["Реквизиты = Новый Массив;"])
            for attr in children["Attributes"]:
                self.attribute(attr)
            self.block(["Форма.ИзменитьРеквизиты(Реквизиты);"])
        for column in children.get("Columns", []):
            self.attribute(column, node.get("name"))
        for cmd in children.get("Commands", []):
            self.objects(
                cmd,
                "Команда",
                f"Команда = Форма.Команды.Добавить({quote(cmd.get('name'))});",
            )
        for param in children.get("Parameters", []):
            self.objects(
                param,
                "Параметр",
                f"Параметр = Форма.Параметры.Добавить({quote(param.get('name'))}, {{type}});",
            )
        for service in custom:
            alias = self.variable(SERVICES[service.tag], node.get("name", ""))
            self.objects(
                service, alias, f"{alias} = {var}.{SERVICES[service.tag]};", level
            )
        for child in children.get("ChildItems", []):
            klass = BY_TAG[child.tag]
            name = child.get("name")
            base = KINDS[klass][1]
            # Локальная переменная листового элемента больше не нужна после его блока.
            if klass in ("ПолеФормы", "ДекорацияФормы", "КнопкаФормы") and (
                self.code_only or len(name) > 20
            ):
                child_var = base
            else:
                child_var = self.variable(base, name)
            parent = "" if node.tag == "Form" else ", " + var
            code = f'{child_var} = Форма.Элементы.Добавить({quote(name)}, Тип("{klass}"){parent});'
            self.objects(child, child_var, code, level + (node.tag != "Form"), klass)

    def attribute(self, node, parent=None):
        path = ", " + quote(parent) if parent else ""
        code = f"Реквизит = Новый РеквизитФормы({quote(node.get('name'))}, {{type}}{path});"
        self.objects(node, "Реквизит", code)

    def render(self, root):
        self.objects(root, "Форма", "Процедура СоздатьФорму(Форма) Экспорт")
        self.lines.extend(["", "КонецПроцедуры"])
        if self.data:
            self.lines.extend(["", "// Дополнительные свойства выгрузки 1С"])
            for i, meta in enumerate(self.data, 1):
                encoded = json.dumps(
                    meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                )
                self.lines.append(f"// @data {i} {encoded}")
        return "\n".join(self.lines) + "\n"


def xml_to_bsl(source, *, code_only=False):
    """Вернуть процедуру. code_only опускает данные для точного восстановления."""
    root = read_form(source)
    for node in root.iter():
        if (
            node.tag in BY_TAG
            and "id" in node.attrib
            and not re.fullmatch(r"-?\d+", node.get("id"))
        ):
            raise FormError(f"Неверный ID элемента {node.get('name')}")
    return Writer(code_only).render(root)
