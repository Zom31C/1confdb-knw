"""XML выгрузки 1С. Сохраняем исходные префиксы, в том числе в значениях QName."""

import xml.etree.ElementTree as ET
from xml.parsers import expat

NAMESPACES = {
    "xmlns": "http://v8.1c.ru/8.3/xcf/logform",
    "xmlns:app": "http://v8.1c.ru/8.2/managed-application/core",
    "xmlns:cfg": "http://v8.1c.ru/8.1/data/enterprise/current-config",
    "xmlns:dcscor": "http://v8.1c.ru/8.1/data-composition-system/core",
    "xmlns:dcssch": "http://v8.1c.ru/8.1/data-composition-system/schema",
    "xmlns:dcsset": "http://v8.1c.ru/8.1/data-composition-system/settings",
    "xmlns:ent": "http://v8.1c.ru/8.1/data/enterprise",
    "xmlns:lf": "http://v8.1c.ru/8.2/managed-application/logform",
    "xmlns:style": "http://v8.1c.ru/8.1/data/ui/style",
    "xmlns:sys": "http://v8.1c.ru/8.1/data/ui/fonts/system",
    "xmlns:v8": "http://v8.1c.ru/8.1/data/core",
    "xmlns:v8ui": "http://v8.1c.ru/8.1/data/ui",
    "xmlns:web": "http://v8.1c.ru/8.1/data/ui/colors/web",
    "xmlns:win": "http://v8.1c.ru/8.1/data/ui/colors/windows",
    "xmlns:xr": "http://v8.1c.ru/8.3/xcf/readable",
    "xmlns:xs": "http://www.w3.org/2001/XMLSchema",
    "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
}
VERSION = "2.19"


class FormError(ValueError):
    """Ошибка исходного XML или процедуры."""


def parse(source):
    def no_dtd(*_):
        raise FormError("Объявления DTD в файле формы не поддерживаются")

    tree = ET.TreeBuilder()
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = no_dtd
    parser.StartElementHandler = tree.start
    parser.EndElementHandler = tree.end
    parser.CharacterDataHandler = tree.data
    try:
        parser.Parse(source, True)
        root = tree.close()
    except (expat.ExpatError, ET.ParseError) as err:
        raise FormError(f"Ошибка XML: {err}") from err
    for node in root.iter():
        if len(node) and not (node.text or "").strip():
            node.text = None
        if not (node.tail or "").strip():
            node.tail = None
    return root


def read_form(source):
    root = parse(source)
    if (
        root.tag != "Form"
        or root.get("xmlns", NAMESPACES["xmlns"]) != NAMESPACES["xmlns"]
    ):
        raise FormError("Ожидается Ext/Form.xml управляемой формы с корнем Form")
    validate(source)
    return root


def validate(source):
    try:
        ET.fromstring(source)
    except ET.ParseError as err:
        raise FormError(f"Ошибка XML: {err}") from err


def element(tag, value=None, **attrs):
    result = ET.Element(tag, attrs)
    result.text = value
    return result


def ensure(node, tag):
    child = node.find(tag)
    return child if child is not None else ET.SubElement(node, tag)


def compact(node):
    return ET.tostring(node, encoding="unicode").replace("\r", "&#13;")
