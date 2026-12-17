"""ОписаниеТипов и квалификаторы примитивных типов."""

import re

from .syntax import Call, Ref, quote, string
from .xmlio import FormError, compact, element

TYPES = {
    "xs:string": "Строка",
    "xs:decimal": "Число",
    "xs:boolean": "Булево",
    "xs:dateTime": "Дата",
    "v8:ValueTable": "ТаблицаЗначений",
    "v8:ValueTree": "ДеревоЗначений",
    "v8:ValueList": "СписокЗначений",
    "v8:UUID": "УникальныйИдентификатор",
    "v8:Type": "Тип",
    "v8:TypeDescription": "ОписаниеТипов",
    "v8:StandardPeriod": "СтандартныйПериод",
    "v8ui:Picture": "Картинка",
    "cfg:DynamicList": "ДинамическийСписок",
    "cfg:CatalogRef": "СправочникСсылка",
    "cfg:CatalogObject": "СправочникОбъект",
    "cfg:DocumentRef": "ДокументСсылка",
    "cfg:DocumentObject": "ДокументОбъект",
    "cfg:EnumRef": "ПеречислениеСсылка",
    "cfg:DefinedType": "ОпределяемыйТип",
    "cfg:ExternalDataProcessorObject": "ВнешняяОбработкаОбъект",
    "cfg:DataProcessorObject": "ОбработкаОбъект",
    "cfg:ReportObject": "ОтчетОбъект",
    "cfg:ExternalReportObject": "ВнешнийОтчетОбъект",
    "cfg:InformationRegisterRecordManager": "РегистрСведенийМенеджерЗаписи",
    "cfg:ChartOfCharacteristicTypesRef": "ПланВидовХарактеристикСсылка",
    "cfg:ChartOfAccountsRef": "ПланСчетовСсылка",
    "cfg:BusinessProcessRef": "БизнесПроцессСсылка",
    "cfg:TaskRef": "ЗадачаСсылка",
}
BY_RU = {name.casefold(): tag for tag, name in TYPES.items()}
DATES = {"Date": "Дата", "Time": "Время", "DateTime": "ДатаВремя"}


def xml_type(name):
    prefix, dot, tail = name.partition(".")
    tag = BY_RU.get(prefix.casefold())
    if not tag and not re.fullmatch(r"\w+:\w+", prefix):
        raise FormError(f"Неизвестный тип {name!r}. Укажите имя с префиксом XML")
    return (tag or prefix) + dot + tail


def integer(value, limit):
    if (
        not isinstance(value, Ref)
        or not value.name.isdecimal()
        or int(value.name) > limit
    ):
        raise FormError(f"Требуется целое число от 0 до {limit}")
    return value.name


def build_type(expr):
    if not isinstance(expr, Call) or expr.name != "новый описаниетипов":
        raise FormError("Ожидается Новый ОписаниеТипов(...)")
    expr.check(0, 5)
    result = element("Type")
    if not expr.args:
        return result
    types = [xml_type(t.strip()) for t in string(expr.args[0]).split(",")]
    for t in types:
        result.append(
            element("v8:TypeSet" if t.startswith("cfg:DefinedType.") else "v8:Type", t)
        )
    qualifiers = {}
    for qual in expr.args[1:]:
        if qual is None:
            continue
        if (
            not isinstance(qual, Call)
            or qual.name
            not in (
                "новый квалификаторычисла",
                "новый квалификаторыстроки",
                "новый квалификаторыдаты",
            )
            or qual.name in qualifiers
        ):
            raise FormError("Неверные или повторные квалификаторы типа")
        qualifiers[qual.name] = qual
    if "xs:decimal" in types:
        digits = frac = "0"
        sign = "Any"
        q = qualifiers.pop("новый квалификаторычисла", None)
        if q:
            q.check(1, 3)
            digits = integer(q.args[0], 38)
            if len(q.args) >= 2:
                frac = integer(q.args[1], int(digits))
            if len(q.args) == 3:
                if q.args[2] == Ref("допустимыйзнак.неотрицательный"):
                    sign = "Nonnegative"
                elif q.args[2] != Ref("допустимыйзнак.любой"):
                    raise FormError("Неверный ДопустимыйЗнак")
        n = element("v8:NumberQualifiers")
        n.extend(
            [
                element("v8:Digits", digits),
                element("v8:FractionDigits", frac),
                element("v8:AllowedSign", sign),
            ]
        )
        result.append(n)
    if "xs:string" in types:
        length, allowed = "0", "Variable"
        q = qualifiers.pop("новый квалификаторыстроки", None)
        if q:
            q.check(1, 2)
            length = integer(q.args[0], 1073741823)
            if len(q.args) == 2:
                if q.args[1] == Ref("допустимаядлина.фиксированная"):
                    allowed = "Fixed"
                elif q.args[1] != Ref("допустимаядлина.переменная"):
                    raise FormError("Неверная ДопустимаяДлина")
        n = element("v8:StringQualifiers")
        n.extend([element("v8:Length", length), element("v8:AllowedLength", allowed)])
        result.append(n)
    if "xs:dateTime" in types:
        part = "DateTime"
        q = qualifiers.pop("новый квалификаторыдаты", None)
        if q:
            q.check(1)
            part = next(
                (
                    k
                    for k, v in DATES.items()
                    if q.args[0] == Ref("частидаты." + v.casefold())
                ),
                None,
            )
            if not part:
                raise FormError("Неверное значение ЧастиДаты")
        n = element("v8:DateQualifiers")
        n.append(element("v8:DateFractions", part))
        result.append(n)
    if qualifiers:
        raise FormError("Квалификатор не соответствует типу")
    return result


def describe(node):
    """Выводим только типы, которые восстанавливаются без потерь."""
    if node is None:
        return None
    names = []
    for child in node:
        if child.tag in ("v8:Type", "v8:TypeSet"):
            prefix, dot, tail = (child.text or "").partition(".")
            names.append(TYPES.get(prefix, prefix) + dot + tail)
    args = [quote(", ".join(names))] if names else []
    num = node.find("v8:NumberQualifiers")
    if num is not None:
        digits = num.findtext("v8:Digits", "0")
        frac = num.findtext("v8:FractionDigits", "0")
        sign = (
            ", ДопустимыйЗнак.Неотрицательный"
            if num.findtext("v8:AllowedSign") == "Nonnegative"
            else ""
        )
        if digits != "0" or frac != "0" or sign:
            args.extend(["", f"Новый КвалификаторыЧисла({digits}, {frac}{sign})"])
    st = node.find("v8:StringQualifiers")
    if st is not None:
        length = st.findtext("v8:Length", "0")
        fixed = (
            ", ДопустимаяДлина.Фиксированная"
            if st.findtext("v8:AllowedLength") == "Fixed"
            else ""
        )
        if length != "0" or fixed:
            args.extend([""] * (3 - len(args)))
            args.append(f"Новый КвалификаторыСтроки({length}{fixed})")
    date = node.find("v8:DateQualifiers")
    part = (
        date.findtext("v8:DateFractions", "DateTime")
        if date is not None
        else "DateTime"
    )
    if part in DATES and part != "DateTime":
        args.extend([""] * (4 - len(args)))
        args.append(f"Новый КвалификаторыДаты(ЧастиДаты.{DATES[part]})")
    code = "Новый ОписаниеТипов(" + ", ".join(args) + ")"
    # Нестандартное содержимое Type сохранится целиком вне процедуры.
    from .syntax import Parser

    try:
        parser = Parser(code)
        expr = parser.expression()
        if parser.tokens[parser.pos][0] == "end" and compact(
            build_type(expr)
        ) == compact(node):
            return code
    except FormError:
        pass
    return None
