"""Управляемые формы 4.x. Адаптер elem.json к общему генератору BSL.

Внутренние узлы существуют только в памяти. Это доступное из базы подмножество
макета. В частности, отсутствие связи с данными не означает, что поля нет.
"""

import json
from types import SimpleNamespace

from ..db.writer import PLATFORM_TYPE_UUIDS, _unquote
from ..v8.ext_exception import ExtException
from ..v8.MetaDataObject.form_elements4 import FormElements4, Group
from .cf_events import EVENT_NAMES
from .exporter import Writer
from .schema import BY_TAG
from .syntax import quote
from .values import localized
from .xmlio import FormError, element, ensure

_ELEMENT_UUID = "02023637-7868-4a5f-8576-835a76e0c9ba"

# Подвид непосредственно перед именем. Позиция имени зависит от счётчиков
# прав доступа. Коды сопоставлены с выгрузкой тех же объектов в Form.xml.
_KINDS = {
    "Field": {
        "1": "LabelField",
        "2": "InputField",
        "3": "CheckBoxField",
        "4": "PictureField",
        "5": "RadioButtonField",
        "6": "SpreadSheetDocumentField",
        "7": "TextDocumentField",
        "8": "CalendarField",
        "9": "ProgressBarField",
        "10": "TrackBarField",
        "11": "ChartField",
        "14": "GraphicalSchemaField",
        "15": "HTMLDocumentField",
        "17": "FormattedDocumentField",
        "19": "PlannerField",
    },
    "Decoration": {"0": "LabelDecoration", "1": "PictureDecoration"},
    "ItemAddition": {
        "0": "SearchStringAddition",
        "1": "ViewStatusAddition",
        "2": "SearchControlAddition",
    },
}
_KINDS["Group"] = {
    "0": "CommandBar",
    "1": "Popup",
    "2": "ColumnGroup",
    "3": "Pages",
    "4": "Page",
    "5": "UsualGroup",
    "6": "ButtonGroup",
}
_BUTTONS = {"0": "CommandBarButton", "1": "UsualButton", "2": "Hyperlink"}
_STANDARD = {
    "Catalog": {"-2": "Code", "-3": "Description", "-4": "Parent", "-5": "Owner"},
    "Document": {"-2": "Number", "-3": "Date"},
    "InformationRegister": {"-2": "Period"},
    "ExchangePlan": {
        "-2": "Code",
        "-3": "Description",
        "-9": "SentNo",
        "-10": "ReceivedNo",
    },
    "BusinessProcess": {"-2": "Number", "-3": "Date", "-9": "Description"},
}
_OBJECTS = {
    "Catalog": "СправочникОбъект",
    "Document": "ДокументОбъект",
    "DataProcessor": "ОбработкаОбъект",
    "ExternalDataProcessor": "ВнешняяОбработкаОбъект",
    "Report": "ОтчетОбъект",
    "ExternalReport": "ВнешнийОтчетОбъект",
    "BusinessProcess": "БизнесПроцессОбъект",
    "Task": "ЗадачаОбъект",
}
_REFS = {
    "Catalog": "СправочникСсылка",
    "Document": "ДокументСсылка",
    "Enum": "ПеречислениеСсылка",
    "Task": "ЗадачаСсылка",
    "BusinessProcess": "БизнесПроцессСсылка",
    "ChartOfAccounts": "ПланСчетовСсылка",
    "ChartOfCharacteristicType": "ПланВидовХарактеристикСсылка",
}
_TYPES = {
    **PLATFORM_TYPE_UUIDS,
    "65abad24-838b-4987-8b35-ed9e2bd4d9c8": "ДинамическийСписок",
    "e603103e-a318-4edc-a014-b1c6cf94d49f": "ТабличныйДокумент",
    "ebf766b1-f32c-11d3-9851-008048da1252": "ТекстовыйДокумент",
    "140b5ff4-37b1-4df5-b5ec-a0bfd2b94f8f": "ФорматированнаяСтрока",
    "9cd510c7-abfc-11d4-9434-004095e12fc7": "Цвет",
    "e6f51714-91cb-4dce-94fe-90ae3e3e1ad1": "Картинка",
}


def at(seq, index, default=None):
    if isinstance(seq, list) and 0 <= index < len(seq):
        return seq[index]
    return default


def type_expression(pattern, resolved, owner):
    """Ссылаемся на объект по результату разрешения UUID при сборке базы."""
    types = []
    qualifiers = {}
    if _unquote(at(pattern, 0)) == "Pattern":
        for part in pattern[1:]:
            code = _unquote(at(part, 0))
            value = at(part, 1)
            if code == "#":
                if value == "Родитель" and owner and owner[0] in _OBJECTS:
                    types.append(_OBJECTS[owner[0]] + "." + owner[1])
                elif value in _TYPES:
                    types.append(_TYPES[value])
                else:
                    # Неразрешённые ссылки дополнятся из form_attribute.
                    continue
            elif code in ("S", "N", "D", "B"):
                types.append(
                    {"S": "Строка", "N": "Число", "D": "Дата", "B": "Булево"}[code]
                )
                if code == "S" and str(value).isdigit() and int(value):
                    fixed = (
                        ", ДопустимаяДлина.Фиксированная" if at(part, 2) == "1" else ""
                    )
                    qualifiers[3] = f"Новый КвалификаторыСтроки({value}{fixed})"
                if code == "N" and str(value).isdigit() and int(value):
                    frac = at(part, 2, "0")
                    if str(frac).isdigit():
                        sign = (
                            ", ДопустимыйЗнак.Неотрицательный"
                            if at(part, 3) == "1"
                            else ""
                        )
                        qualifiers[2] = (
                            f"Новый КвалификаторыЧисла({value}, {frac}{sign})"
                        )
                if code == "D" and _unquote(value) in ("D", "T"):
                    date = "Дата" if _unquote(value) == "D" else "Время"
                    qualifiers[4] = f"Новый КвалификаторыДаты(ЧастиДаты.{date})"
    for piece in (resolved or "").split(" | "):
        if piece.startswith("Ссылка: ") and not any("Объект." in t for t in types):
            cls, _, name = piece[8:].partition("/")
            if cls in _REFS and name:
                types.append(_REFS[cls] + "." + name)
        elif piece in ("Булево", "Число", "Дата", "Строка") or piece in _TYPES.values():
            types.append(piece)
    if not types:
        return None
    args = [quote(", ".join(dict.fromkeys(types)))]
    args.extend(qualifiers.get(i, "") for i in range(1, max(qualifiers, default=0) + 1))
    return "Новый ОписаниеТипов(" + ", ".join(args) + ")"


def caption(node, raw, index):
    items = at(raw, index)
    if not isinstance(items, list):
        return
    for pair in items[2:]:
        lang, text = _unquote(at(pair, 0)), _unquote(at(pair, 1))
        if lang == "ru" and isinstance(text, str) and text:
            node.append(localized(node.tag, "Title", text))
            return


def event_blocks(raw):
    """События вида поля вложены в его настройки. Дочерние элементы имеют свои события."""
    for block in raw:
        if not isinstance(block, list) or len(block) < 3:
            continue
        if at(at(block, 1), 1) == _ELEMENT_UUID:
            continue
        yield block
        if len(block) > 3:
            yield from event_blocks(block)


def bindings(node, raw):
    """Узнаём событие по UUID, в частности при произвольном имени обработчика."""
    used = set()
    for block in event_blocks(raw):
        count = at(block, 0)
        if not isinstance(count, str) or not count.isdigit() or len(count) > 3:
            continue
        count = int(count)
        if not 0 < count <= 60 or 2 * count >= len(block):
            continue
        for i in range(1, 2 * count + 1, 2):
            name = EVENT_NAMES.get(str(block[i]))
            handler = _unquote(block[i + 1])
            if name and name not in used and isinstance(handler, str) and handler:
                ensure(node, "Events").append(element("Event", handler, name=name))
                used.add(name)


def path_index(props):
    """Положительные номера колонок таблиц и полей динамического списка."""
    index = {}
    for prop in props:
        columns = {str(c["id"]): c["name"] for c in prop.get("child") or []}
        settings = at(prop.get("raw"), 14)
        if isinstance(settings, list):
            values = {}
            for i in range(2, len(settings) - 1, 2):
                key = _unquote(settings[i])
                if isinstance(key, str) and key.startswith(
                    ("FieldsMapItem", "FiledsMapItem")
                ):
                    values[key.replace("Fileds", "Fields")] = _unquote(
                        at(settings[i + 1], 1)
                    )
            for key, number in values.items():
                target = values.get(key.replace("ItemId", "ItemName"))
                if "ItemId" in key and number and isinstance(target, str):
                    columns[str(number)] = target
        index[str(prop.get("id"))] = (prop["name"], columns)
    return index


class CFWriter(Writer):
    def __init__(self, conn, oid, parent_id, elem):
        super().__init__(code_only=True)
        self.types = {}
        self.elem = elem
        self.props = path_index(elem.get("props") or [])
        self.owner = conn.execute(
            "SELECT type,name FROM meta_object WHERE id=?", (parent_id,)
        ).fetchone()
        self.by_uuid = {}
        for table in ("meta_attribute", "meta_tabular"):
            self.by_uuid.update(
                conn.execute(
                    f"SELECT uuid,name FROM {table} WHERE object_id=? AND uuid IS NOT NULL",
                    (parent_id,),
                )
            )
        self.resolved = dict(
            conn.execute(
                "SELECT name,type_str FROM form_attribute WHERE form_id=?", (oid,)
            )
        )
        self.params = dict(
            conn.execute(
                "SELECT name,type_str FROM form_parameter WHERE form_id=?", (oid,)
            )
        )

    def type_code(self, node):
        return self.types.get(node)

    def data_path(self, link):
        prop = self.props.get(str(at(at(link, 1), 0)))
        if not prop:
            return None
        name, columns = prop
        parts = [name]
        for segment in link[2:]:
            number = str(at(segment, 0))
            if number == "0":
                value = self.by_uuid.get(at(segment, 1))
            elif (
                number.startswith("-")
                and self.owner
                and self.resolved.get(name, "") == "Ссылка: " + "/".join(self.owner)
            ):
                value = _STANDARD.get(self.owner[0], {}).get(number)
            else:
                value = columns.get(number)
            if not value:
                return None
            parts.append(value)
        return ".".join(parts)

    def controls(self, parent, tree, data, path=""):
        for item in tree or []:
            kind, name = item["type"], item["name"]
            key = path + name
            record = data.get(key, {})
            raw = record.get("raw") or []
            try:
                pos = raw.index('"' + name + '"')
            except ValueError:
                pos = None
            variant = str(at(raw, pos - 1)) if pos is not None else ""
            variants = _KINDS.get(kind)
            tag = variants.get(variant) if variants else kind
            if tag not in BY_TAG:
                tag = {
                    "Group": "UsualGroup",
                    "Field": "InputField",
                    "Decoration": "LabelDecoration",
                    "ItemAddition": "SearchStringAddition",
                }.get(kind)
            if not tag:
                continue
            child = element(tag, name=name)
            ensure(parent, "ChildItems").append(child)
            if pos is not None:
                shift = {"Field": 3, "Table": 4}.get(kind, 1)
                caption(child, raw, pos + shift)
                if kind in ("Field", "Table"):
                    link = at(raw, pos + shift + 2)
                    value = self.data_path(link) or record.get("ПутьКДанным")
                    if value:
                        child.append(element("DataPath", value))
                elif kind == "Button" and variant in _BUTTONS:
                    child.append(element("Type", _BUTTONS[variant]))
            elif record.get("ПутьКДанным"):
                child.append(element("DataPath", record["ПутьКДанным"]))
            if record.get("ИмяКоманды"):
                child.append(
                    element("CommandName", "Form.Command." + record["ИмяКоманды"])
                )
            bindings(child, raw)
            if kind in ("Table", "Field", "Decoration", "ItemAddition"):
                self.command_bars(child, raw)
            self.controls(child, item.get("child"), data, key + "/")

    def command_bars(self, root, header):
        # Панели и контекстные меню не входят в tree. Group.decode изменяет
        # локальную копию raw, открытая БД остаётся неизменной.
        for raw in header:
            ident = at(at(raw, 1), 0)
            if root.tag == "Form":
                if ident != "-1":
                    continue
                tag = "AutoCommandBar"
            elif at(at(raw, 1), 1) == _ELEMENT_UUID:
                try:
                    pos = Group.get_name_node_offset(raw)
                except (ExtException, ValueError, IndexError, TypeError):
                    continue
                tag = {"8": "ContextMenu", "9": "AutoCommandBar"}.get(
                    str(at(raw, pos - 1))
                )
                if not tag or at(raw, pos + 15) == "0":
                    continue
            else:
                continue
            model = SimpleNamespace(
                props=self.elem.get("props"),
                commands=self.elem.get("commands"),
                elements_data={},
            )
            decoder = FormElements4(model)
            try:
                decoder.create_prop_index_by_id()
                decoder.create_commands_index_by_id()
                bar = Group.decode(decoder, "", raw)
            except (ExtException, ValueError, IndexError, KeyError, TypeError):
                continue
            if bar.get("child"):
                node = element(tag, name=bar["name"], id=str(ident))
                self.controls(
                    node, bar["child"], model.elements_data, bar["name"] + "/"
                )
                root.append(node)

    def layout(self, header):
        if not isinstance(self.elem.get("tree"), list):
            raise FormError("Нет дерева управляемой формы в elem.json")
        root = element("Form")
        # У служебных форм дерево может быть пустым, а заголовок задан.
        caption(root, header, 10)
        if at(header, 9) == "0":
            root.append(element("AutoTitle", "false"))
        bindings(root, header)
        self.command_bars(root, header)
        self.controls(root, self.elem.get("tree"), self.elem.get("data") or {})
        for prop in self.elem.get("props") or []:
            name = prop["name"]
            node = element("Attribute", name=name)
            raw = prop.get("raw") or []
            self.types[node] = type_expression(
                at(raw, 5), self.resolved.get(name), self.owner
            )
            caption(node, raw, 4)
            for i, key in ((10, "MainAttribute"), (11, "SavedData")):
                if at(raw, i) == "1":
                    node.append(element(key, "true"))
            for col in prop.get("child") or []:
                column = element("Column", name=col["name"])
                self.types[column] = type_expression(at(col.get("raw"), 5), None, None)
                caption(column, col.get("raw"), 4)
                ensure(node, "Columns").append(column)
            ensure(root, "Attributes").append(node)
        for command in self.elem.get("commands") or []:
            node = element("Command", name=command["name"])
            raw = command.get("raw") or []
            caption(node, raw, 3)
            action = _unquote(at(raw, 8))
            if isinstance(action, str) and action:
                node.append(element("Action", action))
            ensure(root, "Commands").append(node)
        for param in self.elem.get("params") or []:
            name = param["name"]
            node = element("Parameter", name=name)
            raw = param.get("raw") or []
            self.types[node] = type_expression(
                at(raw, 2), self.params.get(name), self.owner
            )
            if at(raw, 3) == "1":
                node.append(element("KeyParameter", "true"))
            ensure(root, "Parameters").append(node)
        if not len(root) and not header:
            raise FormError(
                "В elem.json нет разобранных элементов или реквизитов формы"
            )
        return self.render(root)


def render_cf(conn, oid, parent_id, data):
    elem = json.loads(data)
    header = json.loads(
        conn.execute(
            "SELECT header_json FROM meta_object WHERE id=?", (oid,)
        ).fetchone()[0]
    )
    if str(header.get("Тип формы", "")) == "0":
        raise FormError("Обычные формы не поддерживаются. Нужна управляемая форма")
    form = at(at(at(header.get("form"), 0), 0), 1) or []
    return (
        "// Частичное описание из elem.json. Сохранены только распознанные свойства и связи.\n"
        + CFWriter(conn, oid, parent_id, elem).layout(form)
    )
