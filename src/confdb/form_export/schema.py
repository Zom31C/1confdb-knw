"""Правила построения узлов Form.xml. Сначала свойства, затем служебные узлы и коллекции."""

from .names import ENUMS, FIELDS, GROUPS
from .xmlio import element

KINDS = {
    "ПолеФормы": ("ВидПоляФормы", "Поле", FIELDS),
    "ГруппаФормы": ("ВидГруппыФормы", "Группа", GROUPS),
    "ДекорацияФормы": (
        "ВидДекорацииФормы",
        "Декорация",
        {"LabelDecoration": "Надпись", "PictureDecoration": "Картинка"},
    ),
    "КнопкаФормы": ("ВидКнопкиФормы", "Кнопка", {"Button": ""}),
    "ТаблицаФормы": ("", "Таблица", {"Table": ""}),
    "ДополнениеЭлементаФормы": (
        "ВидДополненияЭлементаФормы",
        "Дополнение",
        {
            "SearchStringAddition": "ОтображениеСтрокиПоиска",
            "ViewStatusAddition": "ОтображениеСостоянияПросмотра",
            "SearchControlAddition": "УправлениеПоиском",
        },
    ),
}
BY_TAG = {tag: name for name, (_, _, tags) in KINDS.items() for tag in tags}
FIRST_KIND = {
    "ПолеФормы": "InputField",
    "ГруппаФормы": "UsualGroup",
    "ДекорацияФормы": "LabelDecoration",
    "КнопкаФормы": "Button",
    "ТаблицаФормы": "Table",
    "ДополнениеЭлементаФормы": "SearchStringAddition",
}
COLLECTIONS = {
    "Attributes": "Attribute",
    "Commands": "Command",
    "Parameters": "Parameter",
    "Columns": "Column",
    "ChildItems": None,
}
SERVICES = {
    "AutoCommandBar": "КоманднаяПанель",
    "ContextMenu": "КонтекстноеМеню",
    "ExtendedTooltip": "РасширеннаяПодсказка",
}
ADDITIONS = {
    "SearchStringAddition": ("СтрокаПоиска", "SearchStringRepresentation"),
    "ViewStatusAddition": ("СостояниеПросмотра", "ViewStatusRepresentation"),
    "SearchControlAddition": ("УправлениеПоиском", "SearchControl"),
}

# Значения, которые конструктор добавляет в XML и не требует в процедуре.
IMPLICIT = {
    "Button": {"Type": "UsualButton"},
    "UsualGroup": {"Behavior": "Usual"},
    "CheckBoxField": {"CheckBoxType": "Auto"},
    "RadioButtonField": {"RadioButtonType": "Auto"},
    "Pages": {"PagesRepresentation": "TabsOnTop"},
}
# Явно записанные в исходной выгрузке значения по умолчанию.
DEFAULTS = {
    "Visible": "true",
    "Enabled": "true",
    "ReadOnly": "false",
    "ShowTitle": "true",
    "DefaultButton": "false",
    "DefaultItem": "false",
    "AutoTitle": "true",
    "SavedData": "false",
    "MainAttribute": "false",
    "ModifiesSavedData": "false",
    "KeyParameter": "false",
    "AutoMaxWidth": "true",
    "AutoMaxHeight": "true",
    "Hyperlink": "false",
    "PasswordMode": "false",
    "MultiLine": "false",
    "TitleLocation": "Auto",
    "CurrentRowUse": "DontUse",
    "ToolTipRepresentation": "Auto",
    "AutoRefresh": "false",
    "AutoRefreshPeriod": "60",
    "UpdateOnDataChange": "Auto",
    "EditMode": "EnterOnInput",
    "FileDragMode": "AsFile",
}
# Положение узлов для новых форм. Выгрузка с другим порядком запоминает его отдельно.
_ORDER = {
    "Form": """Title Width Height Group HorizontalSpacing VerticalSpacing WindowOpeningMode
        AutoTitle AutoFillCheck CommandBarLocation ShowTitle ShowCloseButton CommandSet""",
    "Attribute": "Title Type MainAttribute SavedData FillCheck View Edit Save Settings UseAlways",
    "Column": "Title Type",
    "Command": """Title ToolTip Use Shortcut Picture Action Representation ModifiesSavedData
        CurrentRowUse AssociatedTableElementId""",
    "Parameter": "Type KeyParameter",
    "Button": """Type Visible UserVisible Enabled DefaultButton SkipOnInput DefaultItem Width
        MaxWidth AutoMaxWidth Height MaxHeight AutoMaxHeight HorizontalStretch Representation
        Title ToolTip ToolTipRepresentation CommandName Picture LocationInCommandBar""",
    "Table": """Representation Visible UserVisible Enabled ReadOnly CommandBarLocation
        SkipOnInput DefaultItem Width Height HeightInTableRows HorizontalStretch VerticalStretch
        ChangeRowSet ChangeRowOrder AutoInsertNewRow Header Footer UseAlternationRowColor
        EnableStartDrag EnableDrag FileDragMode DataPath RowPictureDataPath Title TitleLocation
        ToolTip SearchStringLocation ViewStatusLocation SearchControlLocation AutoRefresh
        AutoRefreshPeriod Period ChoiceFoldersAndItems RestoreCurrentRow TopLevelParent
        ShowRoot AllowRootChoice UpdateOnDataChange AllowGettingCurrentRowURL RowFilter""",
    "group": """Visible UserVisible Enabled ReadOnly EnableContentChange Title TitleFont
        TitleTextColor ToolTip ToolTipRepresentation Width Height HorizontalStretch VerticalStretch
        Group HorizontalSpacing VerticalSpacing Behavior Representation ShowTitle PagesRepresentation""",
    "field": """DataPath Visible UserVisible Enabled ReadOnly SkipOnInput DefaultItem Title
        TitleLocation TitleHeight TitleFont TitleTextColor ToolTip ToolTipRepresentation
        ShowInHeader ShowInFooter EditMode CheckBoxType RadioButtonType Width MaxWidth
        AutoMaxWidth Height MaxHeight AutoMaxHeight HorizontalStretch VerticalStretch
        MultiLine PasswordMode Mask Format EditFormat DropListButton ChoiceButton
        ClearButton OpenButton QuickChoice InputHint""",
    "other": "Visible UserVisible Enabled Width Height HorizontalStretch VerticalStretch Title ToolTip",
}
_TAIL = """ContextMenu AutoCommandBar ExtendedTooltip SearchStringAddition ViewStatusAddition
    SearchControlAddition Events ChildItems Attributes Commands Parameters Columns CommandInterface"""
_ORDERS = {k: {tag: i for i, tag in enumerate(v.split())} for k, v in _ORDER.items()}
_END = {tag: 1000 + i for i, tag in enumerate(_TAIL.split())}


def ordering(tag, custom=None):
    if custom:
        ranks = {prop: i for i, prop in enumerate(custom)}
        default = ordering(tag)

        def rank(prop):
            if prop in ranks:
                return (ranks[prop], 1)
            # Новые свойства попадают перед следующей секцией выгрузки.
            index = next(
                (i for i, p in enumerate(custom) if default(p) > default(prop)),
                len(custom),
            )
            return (index, 0, default(prop))

        return rank
    group = "field" if tag in FIELDS else "group" if tag in GROUPS else "other"
    order = _ORDERS.get(tag, _ORDERS[group])
    return lambda prop: (order.get(prop, _END.get(prop, 500)), prop)


def enum_for(owner, tag):
    if tag == "Representation":
        return ENUMS.get({"Button": "ButtonRep", "UsualGroup": "UsualGroup"}.get(owner))
    if tag == "Type" and owner == "Button":
        return ENUMS["Button"]
    return ENUMS.get(tag)


def services(tag, name):
    """Шаблоны служебных элементов с относительными ID."""
    result = []
    if tag == "Form":
        return [element("AutoCommandBar", name="ФормаКоманднаяПанель", id="-1")]
    if tag not in BY_TAG:
        return result
    offset = 0

    def add(kind, prefix):
        nonlocal offset
        offset += 1
        suffix = SERVICES[kind] if kind in SERVICES else ADDITIONS[kind][0]
        return element(kind, name=prefix + suffix, id=str(offset))

    if tag not in GROUPS and tag != "Button":
        result.append(add("ContextMenu", name))
    if tag == "Table":
        result.append(add("AutoCommandBar", name))
    result.append(add("ExtendedTooltip", name))
    if tag == "Table":
        for kind, (_, value) in ADDITIONS.items():
            node = add(kind, name)
            source = element("AdditionSource")
            source.extend([element("Item", name), element("Type", value)])
            node.extend(
                [
                    source,
                    add("ContextMenu", node.get("name")),
                    add("ExtendedTooltip", node.get("name")),
                ]
            )
            result.append(node)
    return result
