"""Свойства элементов, локализация и перечисления."""

import re

from .schema import enum_for
from .syntax import Call, Ref, quote, string
from .xmlio import FormError, compact, element

LOCALIZED = {
    "Title",
    "ToolTip",
    "Format",
    "EditFormat",
    "InputHint",
    "FooterText",
    "WarningOnEdit",
    "CollapsedRepresentationTitle",
    "NonselectedPictureText",
}
NUM = re.compile(r"-?\d+(?:\.\d+)?")
LANG = re.compile(r"\s*([\w-]+)\s*=\s*'((?:[^']|'')*)'\s*(?:;|$)")
BOOL = {"истина": "true", "ложь": "false"}
PICTURES = {"Picture", "HeaderPicture"}


def localized(owner, tag, value):
    attrs = (
        {"formatted": "false"}
        if tag == "Title" and owner.endswith("Decoration")
        else {}
    )
    result = element(tag, **attrs)
    if isinstance(value, Call) and value.name == "нстр":
        value.check(1)
        source = string(value.args[0])
        pos = 0
        items = []
        while pos < len(source):
            m = LANG.match(source, pos)
            if not m:
                raise FormError("Ожидается НСтр с переводами вида ru = 'Текст'")
            items.append((m[1], m[2].replace("''", "'")))
            pos = m.end()
    else:
        items = [("ru", string(value))]
    for lang, text in items:
        item = element("v8:item")
        item.extend([element("v8:lang", lang), element("v8:content", text)])
        result.append(item)
    return result


def translations(node):
    pairs = []
    for item in node:
        lang = item.findtext("v8:lang", "")
        if not re.fullmatch(r"[\w-]+", lang):
            return None
        pairs.append((lang, item.findtext("v8:content", "")))
    if not pairs:
        return None
    if len(pairs) == 1 and pairs[0][0] == "ru":
        return pairs[0][1]
    raw = "; ".join(
        lang + " = '" + text.replace("'", "''") + "'" for lang, text in pairs
    )
    return Call("нстр", (raw,))


def make_property(owner, tag, expr):
    if tag in LOCALIZED:
        return localized(owner, tag, expr)
    if tag in PICTURES:
        result = element(tag)
        result.extend(
            [element("xr:Ref", string(expr)), element("xr:LoadTransparent", "true")]
        )
        return result
    if isinstance(expr, Ref):
        if expr.name in BOOL:
            text = BOOL[expr.name]
        elif NUM.fullmatch(expr.name):
            text = expr.name
        else:
            enum = enum_for(owner, tag)
            if enum:
                for key, name in enum[1].items():
                    if expr.name == (enum[0] + "." + name).casefold():
                        return element(tag, key)
            raise FormError(f"Недопустимое значение {expr.name} для {tag}")
    else:
        text = string(expr)
    if tag == "CommandName" and "." not in text and text:
        text = "Form.Command." + text
    return element(tag, text)


def value_code(owner, prop):
    tag, text = prop.tag, prop.text or ""
    if tag in LOCALIZED:
        expr = translations(prop)
        if expr is None or compact(localized(owner, tag, expr)) != compact(prop):
            return None
        if isinstance(expr, Call):
            return "НСтр(" + quote(expr.args[0]) + ")"
        return quote(expr)
    if tag in PICTURES:
        ref = prop.findtext("xr:Ref", "")
        return (
            quote(ref)
            if compact(make_property(owner, tag, ref)) == compact(prop)
            else None
        )
    if len(prop) or prop.attrib or "\r" in text:
        return None
    if tag == "CommandName":
        short = text.removeprefix("Form.Command.")
        if make_property(owner, tag, short).text != text:
            return None
        return quote(short)
    if text in ("true", "false"):
        return "Истина" if text == "true" else "Ложь"
    if NUM.fullmatch(text):
        return text
    enum = enum_for(owner, tag)
    if enum and text in enum[1]:
        return enum[0] + "." + enum[1][text]
    return quote(text)
