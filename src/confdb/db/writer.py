"""Запись распакованного дерева (стадия 3) в SQLite.

Обход результата декодера: каталог объекта содержит `<Класс>.json` (заголовок)
и `<Класс>.id.json` (uuid); корневой объект — `<Класс>.json` в корне дампа
без парного `.id.json`. Модули — `<Класс>.<имя>.bsl`; каждый модуль
дополнительно разбирается на процедуры/функции (таблица method).

Дерево метаданных хранится в обход «как в конфигураторе»: parent_id + ord
(порядок братьев из заголовка родителя), секции — по type, состав подсистем —
в subsystem_content.
"""
import errno
import json
import os
import re
import shutil
import sqlite3
import xml.sax.saxutils
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

import hashlib

from .. import __version__, rights, xdto
from ..bsl_parser import parse_methods
from ..v8 import helper
from . import mxl

ROOT_TYPES = ('Configuration', 'ConfigurationExtension', 'ExternalDataProcessor')

# Ревизия схемы базы знаний. Пишется в файл базы (PRAGMA user_version) при
# создании; сервер отвечает только на базы своей ревизии, а на устаревшую
# возвращает просьбу пересобрать — подстраиваться под каждую старую колонку
# он не должен (решение пользователя 2026-10-08).
# История: 1 — до 2026-10-02; 2 — predefined.parent_ord/uuid и
# predefined_subconto (2026-10-02); 3 — source.file_size/file_sha256
# (2026-10-05); 4 — role_right/role_rls_template/role_rights_state,
# meta_attribute.uuid, meta_tabular.uuid (2026-10-07); 5 —
# role_right.target_flags (2026-10-07); 6 — сам штамп ревизии (2026-10-08);
# 7 — source.extractor_version (версия извлекателя, 2026-10-09).
# Базы ревизий 1-6 штампа извлекателя не имеют.
# 8 — meta_subobject (заглушка для будущих подобъектов: операции веб-сервисов,
# методы HTTP-сервисов, формы, команды) и target_subobject_id в role_right
# (2026-10-10).
# 9 — поддержка выгрузки в файлы (dump): dump_file/dump_state (хэши файлов
# выгрузки для инкрементального обновления), attribute_ref.target_path
# (цель ссылки по пути — позволяет переразрешить ссылку, когда объект
# добавлен позже ссылки) (2026-11-07).
# 10 — enum-маркеры/синонимы, алиасы uuid, составной Pattern (2026-11-10);
# 11 — form_attribute/form_command/form_event/form_parameter, object_property
# (2026-11-11); 12 — проводки Document.RegisterRecords (object_property),
# http_method/webservice_operation, свойства-ссылки (2026-11-12).
# 13 — http_method.http_method: НАСТОЯЩИЙ глагол по коду m[2] вместо имени
# обработчика .upper(); исправлена потеря 2-го+ методов URL-шаблона
# (2026-11-13, отзывы LLM). Данные меняются — нужна пересборка.
# 14 — платформенные типы реквизитов в cf (ХранилищеЗначения, ТаблицаЗначений,
# УникальныйИдентификатор…): канонические uuid платформы в ["#", uuid]
# распознаются (PLATFORM_TYPE_UUIDS) вместо обобщённой «Ссылки»; паритет с
# dump по именам (2026-11-14, полнота извлечения). Данные меняются — пересборка.
# 15 — cf_granule: отпечатки гранул (объект верхнего уровня с деревом)
# декодированного содержимого cf — основа инкрементального обновления базы
# прямо из .cf (cf_update.update_cf, 2026-11-16). Данные не меняются, но
# состояние гранул есть только у баз, собранных/обновлённых ревизией 15+.
# 16 — source.skipped_objects: число пропусков при декодировании с --skip-errors.
# 17 — табличные макеты MXL JSON v2, ресурсы, области, параметры и поиск.
# 18 — skd_schema: полный XML схем компоновки данных (DataCompositionSchema),
# чтобы полные схемы читались из базы без папки выгрузки (skd_tools/skd-1c-builder).
SCHEMA_VERSION = 18

_UPDATE_INDEXES = (
    'CREATE INDEX IF NOT EXISTS ix_role_right_tabular ON role_right(target_tabular_id)',
    'CREATE INDEX IF NOT EXISTS ix_role_right_subobject ON role_right(target_subobject_id)',
    'CREATE INDEX IF NOT EXISTS ix_predef_subconto_kind ON predefined_subconto(kind_id)',
    'CREATE INDEX IF NOT EXISTS ix_subsystem_content_target ON subsystem_content(target_id)',
)


def ensure_update_indexes(conn):
    """Индексы обратных внешних ключей для каскадов в уже собранных базах."""
    for sql in _UPDATE_INDEXES:
        conn.execute(sql)

RE_UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)

# Русские имена типов объектов «как в конфигураторе» (ключ — англ. stem).
TYPE_RU = {
    'Configuration': 'Конфигурация',
    'ConfigurationExtension': 'Расширение конфигурации',
    'ExternalDataProcessor': 'Внешняя обработка',
    'Subsystem': 'Подсистема',
    'CommonModule': 'Общий модуль',
    'CommonForm': 'Общая форма',
    'CommonTemplate': 'Общий макет',
    'CommonPicture': 'Общая картинка',
    'CommonCommand': 'Общая команда',
    'CommonAttribute': 'Общий реквизит',
    'CommandGroup': 'Группа команд',
    'Catalog': 'Справочник',
    'CatalogForm': 'Форма справочника',
    'CatalogCommand': 'Команда справочника',
    'Document': 'Документ',
    'DocumentForm': 'Форма документа',
    'DocumentCommand': 'Команда документа',
    'DocumentJournal': 'Журнал документов',
    'DocumentJournalForm': 'Форма журнала документа',
    'DocumentNumerators': 'Нумератор документов',
    'Enum': 'Перечисление',
    'EnumForm': 'Форма перечисления',
    'Report': 'Отчёт',
    'ReportForm': 'Форма отчёта',
    'ReportCommand': 'Команда отчёта',
    'DataProcessor': 'Обработка',
    'DataProcessorForm': 'Форма обработки',
    'DataProcessorCommand': 'Команда обработки',
    'InformationRegister': 'Регистр сведений',
    'InformationRegisterForm': 'Форма регистра сведений',
    'InformationRegisterCommand': 'Команда регистра сведений',
    'AccumulationRegister': 'Регистр накопления',
    'AccumulationRegisterForm': 'Форма регистра накопления',
    'AccountingRegister': 'Регистр бухгалтерии',
    'AccountingRegisterForm': 'Форма регистра бухгалтерии',
    'CalculationRegister': 'Регистр расчёта',
    'CalculationRegisterForm': 'Форма регистра расчёта',
    'BusinessProcess': 'Бизнес-процесс',
    'BusinessProcessForm': 'Форма бизнес-процесса',
    'Task': 'Задача',
    'TaskForm': 'Форма задачи',
    'ChartOfAccounts': 'План счетов',
    'ChartOfAccountsForm': 'Форма плана счетов',
    'ChartOfCharacteristicType': 'План видов характеристик',
    'ChartOfCharacteristicTypeForm': 'Форма плана видов характеристик',
    'ChartOfCalculationTypes': 'План видов расчёта',
    'ChartOfCalculationTypesForm': 'Форма плана видов расчёта',
    'ExchangePlan': 'План обмена',
    'ExchangePlanForm': 'Форма плана обмена',
    'FilterCriterion': 'Критерий отбора',
    'FilterCriterionForm': 'Форма критерия отбора',
    'Constant': 'Константа',
    'SettingsStorage': 'Хранилище настроек',
    'SettingsStorageForm': 'Форма хранилища настроек',
    'DefinedType': 'Определяемый тип',
    'FunctionalOption': 'Функциональная опция',
    'FunctionalOptionsParameter': 'Параметр функциональных опций',
    'HTTPService': 'HTTP-сервис',
    'WebService': 'Web-сервис',
    'WSReference': 'Ссылка на Web-сервис',
    'XDTOPackage': 'Пакет XDTO',
    'ExternalDataSource': 'Внешний источник данных',
    'ExternalDataSourceTable': 'Таблица внешнего источника данных',
    'ExternalDataSourceCube': 'Куб внешнего источника данных',
    'EventSubscription': 'Подписка на событие',
    'ScheduledJob': 'Регламентное задание',
    'SessionParameter': 'Параметр сеанса',
    'Style': 'Стиль',
    'StyleItem': 'Элемент стиля',
    'Language': 'Язык',
    'Interface': 'Интерфейс',
    'Role': 'Роль',
    'Template': 'Макет',
    'Form': 'Форма',
    'Command': 'Команда',
}

# Коды примитивных типов в дескрипторах типов реквизитов.
PRIMITIVE_TYPES = {
    'S': 'Строка',
    'N': 'Число',
    'D': 'Дата',
    'B': 'Булево',
    'T': 'Тип',
}


# Платформенные типы в cf кодируются НЕ кодом примитива, а каноническим uuid
# платформы в дескрипторе ["#", uuid]. До ревизии 14 они не распознавались и
# выдавались обобщённой «Ссылкой» (пробел полноты из отзыва LLM). Карта
# собрана эмпирически сверкой с XML-выгрузкой (атрибут <v8:Type>v8:…>):
# БП_РФ — 1527 реквизитов, ЗУП_РФ — 1634, совпали все, у каждого типа один
# стабильный uuid. Имена совпадают с dump xmlmeta.V8_TYPES (паритет cf/dump).
# Неизвестный uuid по-прежнему остаётся обобщённой «Ссылкой» — не угадываем.
PLATFORM_TYPE_UUIDS = {
    'e199ca70-93cf-46ce-a54b-6edc88c3a296': 'ХранилищеЗначения',   # ValueStorage
    'fc01b5df-97fe-449b-83d4-218a090e681e': 'УникальныйИдентификатор',  # UUID
    '4772b3b4-f4a3-49c0-a1a5-8cb5961511a3': 'СписокЗначений',       # ValueListType
    'acf6192e-81ca-46ef-93a6-5a6968b78663': 'ТаблицаЗначений',      # ValueTable
    'e603c0f2-92fb-4d47-8f38-a44a381cf235': 'ДеревоЗначений',       # ValueTree
    '2fdc88ec-7c9b-43cd-8ba5-873f043bdd88': 'СтандартныйПериод',    # StandardPeriod
    '3ee983d7-ace7-40f9-bb7e-2e916fcddd56': 'ФиксированнаяСтруктура',  # FixedStructure
    '4500381b-db30-4a10-9db4-990038032acf': 'ФиксированныйМассив',  # FixedArray
    '220455ea-6c85-4513-996f-bbe79ed07774': 'ФиксированноеСоответствие',  # FixedMap
}


# Типы объектов верхнего уровня, на которые могут вести ссылки реквизитов.
# Формы, команды, подсистемы и т.п. целями ссылок не бывают — используется
# для дизамбигуации коллизий имён в таблице ссылочных uuid.
REF_TARGET_TYPES = frozenset((
    'Catalog', 'Document', 'Enum', 'InformationRegister', 'AccumulationRegister',
    'AccountingRegister', 'CalculationRegister', 'ChartOfAccounts',
    'ChartOfCharacteristicType', 'ChartOfCalculationTypes', 'BusinessProcess',
    'Task', 'ExchangePlan', 'DataProcessor', 'Report', 'DocumentJournal',
    'FilterCriterion', 'SettingsStorage',
))


def _unquote(value):
    if isinstance(value, str) and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].replace('""', '"')
    return value


def _read_refmap(path):
    """Таблица {ссылочный uuid: имя объекта} из потока .10 корневого объекта."""
    if not _vexists(path):
        return {}
    try:
        data = _read_json(path)[0][3]
    except (ValueError, OSError, IndexError, TypeError):
        return {}
    res = {}
    for group in data if isinstance(data, list) else []:
        if not isinstance(group, list):
            continue
        for pair in group[1:]:
            if isinstance(pair, list) and len(pair) >= 2 and isinstance(pair[0], str):
                res[pair[0]] = _unquote(pair[1]) if isinstance(pair[1], str) else str(pair[1])
    return res


def _defined_type_map(infos):
    """Собственный ссылочный uuid определяемого типа и состав его членов.

    У DefinedType запись header[0][1] = ["0", <ссылочный uuid>, .., CORE,
    ["Pattern", члены..]] — по ней связываем ссылки с объектом и раскрываем состав.
    """
    dt_map, dt_members = {}, {}
    for rel, info in infos.items():
        if info['stem'] != 'DefinedType':
            continue
        try:
            rec = info['header']['header'][0][1]
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(rec, list) and len(rec) >= 5 and isinstance(rec[1], str):
            dt_map[rec[1]] = rel
            dt_members[rel] = rec[4]
    return dt_map, dt_members


class _TypeResolver:
    """Человекочитаемые строки типов реквизитов по дескрипторам заголовка."""

    def __init__(self, uuid_to_path, name2paths, ref2name, dt_map, dt_members):
        self.uuid_to_path = uuid_to_path
        self.name2paths = name2paths
        self.ref2name = ref2name
        self.dt_map = dt_map
        self.dt_members = dt_members
        self.links = []

    def describe(self, desc):
        """Тип реквизита: простая форма ["Pattern", T], составная под обёрткой
        ["Pattern", T1, T2, …] или составная ["0", N, T1..TN].

        Параллельно заполняет self.links — список (uuid, путь или None) для
        таблицы attribute_ref: зависимость реквизита от объектов метаданных.
        """
        self.links = []
        if not isinstance(desc, list) or not desc:
            return None
        head = str(desc[0]).strip('"')
        if head == 'Pattern':
            if len(desc) <= 1:
                text = None
            elif len(desc) == 2:
                text = self._single(desc[1])
            else:
                # составной тип под обёрткой Pattern: ["Pattern", T1, T2, …].
                # Раньше читался только desc[1] — первый член, остальные типы
                # терялись (пробел из отзыва 2026-11-12: ДокументОснование
                # показывал один документ вместо 28). Разбираем все члены.
                parts = []
                for entry in desc[1:]:
                    part = self._composite_entry(entry)
                    if part and part not in parts:
                        parts.append(part)
                text = ' | '.join(parts) or None
        elif head == '0' and len(desc) > 1 and str(desc[1]).isdigit():
            parts = []
            for entry in desc[2:]:
                part = self._composite_entry(entry)
                if part and part not in parts:
                    parts.append(part)
            text = ' | '.join(parts) or None
        else:
            text = None
        seen = set()
        dedup = []
        for link in self.links:
            if link not in seen:
                seen.add(link)
                dedup.append(link)
        self.links = dedup
        return text

    def _single(self, inner):
        if not isinstance(inner, list) or not inner:
            return None
        code = str(inner[0]).strip('"')
        if code in PRIMITIVE_TYPES:
            name = PRIMITIVE_TYPES[code]
            if code == 'S' and len(inner) > 1:
                name += f'({inner[1]})'
            return name
        if code == '#' and len(inner) > 1:
            return self.ref(inner[1])
        return None

    def _composite_entry(self, entry):
        if not isinstance(entry, list) or not entry:
            return None
        if str(entry[0]).strip('"') != '#':
            return self._single(entry)
        # конкретный член: собственный uuid объекта вложен в дескриптор
        found = []
        self._collect_own(entry[2:], found)
        if found:
            self.links.extend(found)
            return ' | '.join(f'Ссылка: {p}' for _, p in found)
        return self.ref(entry[1]) if len(entry) > 1 else 'Ссылка'

    def _collect_own(self, node, found):
        if isinstance(node, str):
            path = self.uuid_to_path.get(node)
            # команды/формы вложенными не считаются — только ссылочные типы
            if path and self._is_ref_target(path) and (node, path) not in found:
                found.append((node, path))
        elif isinstance(node, list):
            for child in node:
                self._collect_own(child, found)

    @staticmethod
    def _is_ref_target(path):
        parts = path.split('/')
        return len(parts) == 2 and parts[0] in REF_TARGET_TYPES

    def ref(self, uuid, _seen=None):
        """Ссылка по ссылочному uuid: таблица .10, затем определяемые типы."""
        # платформенный тип (ХранилищеЗначения, ТаблицаЗначений…): канонический
        # uuid платформы, не объект конфигурации — имя без ссылки (attribute_ref)
        platform = PLATFORM_TYPE_UUIDS.get(uuid)
        if platform is not None:
            return platform
        name = self.ref2name.get(uuid)
        if name is not None:
            paths = [p for p in self.name2paths.get(name, []) if self._is_ref_target(p)]
            if paths:
                self.links.extend((uuid, p) for p in paths)
                return ' | '.join(f'Ссылка: {p}' for p in paths)
            # имя в таблице .10 есть, а объекта ссылочного типа с ним в этой
            # базе нет — отличие от обобщённого типа ниже: цель известна по
            # имени и просто отсутствует среди извлечённых объектов
            self.links.append((uuid, None))
            return f'Ссылка: {name} (объект не найден в базе)'
        path = self.dt_map.get(uuid)
        if path is not None:
            self.links.append((uuid, path))
            members = self._dt_members(path, _seen or set())
            if members:
                return f'ОпределяемыйТип: {path} ({" | ".join(members)})'
            return f'ОпределяемыйТип: {path}'
        # прямое разрешение по uuid объекта (включая алиасы заголовка): ссылки
        # новых платформ адресуют объект uuid'ом, которого нет ни в таблице .10,
        # ни среди определяемых типов, но который есть в uuid_to_path
        path = self.uuid_to_path.get(uuid)
        if path is not None and self._is_ref_target(path):
            self.links.append((uuid, path))
            return f'Ссылка: {path}'
        # uuid не соответствует ни одному объекту и отсутствует в таблице .10:
        # обобщённый тип платформы (ЛюбаяСсылка, Характеристика) — конкретной
        # цели у него нет и в конфигурации она не описана
        self.links.append((uuid, None))
        return 'Ссылка'

    def _dt_members(self, path, seen):
        if path in seen:
            return []
        seen.add(path)
        node = self.dt_members.get(path)
        if not isinstance(node, list):
            return []
        out = []
        for member in node[1:]:
            if isinstance(member, list) and member and str(member[0]).strip('"') == '#':
                part = self.ref(member[1], seen) if len(member) > 1 else None
            else:
                part = self._single(member)
            if part and part not in out:
                out.append(part)
        return out


# канонический uuid блока полей табличной части в заголовке объекта
VT_FIELDS_KEY = '888744e1-b616-11d4-9436-004095e12fc7'


def _extract_attributes(header, resolver=None, bags=None):
    """Извлекает реквизиты и поля табличных частей: список
    (name, type_str, links, tabular, uuid) в порядке объявления.

    Запись реквизита в заголовке: ["2", CORE, TYPEDESC] (простой тип) или
    ["2", CORE, <uuid>, TYPEDESC, ..] (составной тип — дескриптор в node[3]).
    Поля табличной части — те же записи внутри блока полей секции; tabular —
    имя табличной части (иначе None). uuid — идентификатор самого поля: по нему
    цель права роли (role_right.target_uuid) разрешается в реквизит.

    Дедуп — только внутри одной секции: имя уникально в пределах табличной
    части, а не объекта, поэтому одноимённые поля разных ТЧ и реквизит объекта
    с именем поля ТЧ — разные записи.

    :param bags: список, в который за тот же обход складываются блоки полей
        табличных частей как (имя, объявленное число полей, uuid секции) —
        результат совпадает с _section_bags(header), но заголовок обходится
        один раз (на конфигурации УНФ это 6 млн рекурсивных вызовов на проход).
    """
    result = []
    seen = set()

    def walk(node, section):
        if isinstance(node, dict):
            for child in node.values():
                walk(child, section)
            return
        if not isinstance(node, list):
            return
        name, typedesc, uuid = _attr_record(node)
        if name and (section, name) not in seen:
            seen.add((section, name))
            if resolver:
                result.append((name, resolver.describe(typedesc),
                               list(resolver.links), section, uuid))
            else:
                result.append((name, None, [], section, uuid))
        for i, child in enumerate(node):
            if _is_section_bag(node, i):
                sec_name, sec_uuid = _section_record(node[i - 2])
                if bags is not None and sec_name:
                    bags.append((sec_name, _bag_count(child), sec_uuid))
                walk(child, sec_name or section)
            else:
                walk(child, section)

    walk(header.get('header'), None)
    return result


# маркер CORE у реквизитов справочника/документа и у реквизитов регистра
ATTR_CORE_MARKER = '3'


def _record_uuid(core):
    """uuid именованной записи CORE = [МАРКЕР, [флаг, флаг, uuid], ИМЯ, ...]."""
    inner = core[1]
    if (isinstance(inner, list) and len(inner) >= 3
            and isinstance(inner[2], str) and RE_UUID.match(inner[2])):
        return inner[2]
    return None


def _attr_record(node):
    """(имя, дескриптор типа, uuid) из записи реквизита/поля; None — не запись.

    CORE у полей разных коллекций начинается разным маркером: '3' у реквизитов
    справочника/документа и реквизитов регистра, '0'/'1'/'2' у измерений и
    ресурсов регистра (замер на УНФ: 33949 записей с маркером '3' и 2090 с
    другими, все имена — идентификаторы). Запись с чужим маркером принимается
    только когда на месте uuid: без него отличить поле от похожей структуры
    нечем.
    """
    if not (isinstance(node, list) and len(node) >= 3
            and node[0] == '2' and isinstance(node[1], list)
            and len(node[1]) >= 3 and isinstance(node[1][2], str)):
        return None, None, None
    core = node[1]
    uuid = _record_uuid(core)
    if core[0] != ATTR_CORE_MARKER and not uuid:
        return None, None, None
    if isinstance(node[2], list):
        typedesc = node[2]
    elif len(node) > 3 and isinstance(node[3], list):
        typedesc = node[3]
    else:
        typedesc = None
    return _unquote(core[2]), typedesc, uuid


def _section_record(rec):
    """(имя, uuid) табличной части из записи секции, иначе (None, None).

    CORE имени вложен в запись секции произвольно глубоко —
    ["1", ["11", uuid, .., ["0", CORE], ..], ..], поэтому обход в ширину.
    """
    stack = [rec]
    while stack:
        node = stack.pop(0)
        if isinstance(node, list):
            if (len(node) >= 3 and str(node[0]) == ATTR_CORE_MARKER
                    and isinstance(node[2], str) and node[2].startswith('"')):
                return _unquote(node[2]), _record_uuid(node)
            stack.extend(node)
    return None, None


def _is_section_bag(parent, idx):
    """Блок полей секции: [.., ЗАПИСЬ_СЕКЦИИ, 1, [VT_FIELDS_KEY, N, поля..], ..]."""
    node = parent[idx]
    return (isinstance(node, list) and bool(node) and node[0] == VT_FIELDS_KEY
            and idx >= 2 and str(parent[idx - 1]) == '1'
            and isinstance(parent[idx - 2], list))


def _section_bags(header):
    """Блоки полей табличных частей: (имя, объявленное число полей, uuid).

    Второй элемент блока — счётчик записей: [VT_FIELDS_KEY, '2', поле, поле].
    Он равен числу извлечённых полей (проверено на всех 1609 блоках базы УНФ
    и на 3 блоках тестовой конфигурации), поэтому по нему отличают
    «в конфигурации полей не объявлено» от «поля не извлечены».
    """
    result = []

    def walk(node):
        if isinstance(node, dict):
            for child in node.values():
                walk(child)
            return
        if not isinstance(node, list):
            return
        for i, child in enumerate(node):
            if _is_section_bag(node, i):
                name, uuid = _section_record(node[i - 2])
                if name:
                    result.append((name, _bag_count(child), uuid))
            walk(child)

    walk(header.get('header'))
    return result


def _bag_count(bag):
    """Объявленное число полей блока; None — счётчик не распознан."""
    try:
        count = int(bag[1])
    except (IndexError, TypeError, ValueError):
        return None
    return count if count >= 0 else None


def _tabular_rows(bags):
    """(имя, uuid) табличных частей: без повторов, в порядке объявления."""
    result = []
    seen = set()
    for name, _count, uuid in bags:
        if name not in seen:
            seen.add(name)
            result.append((name, uuid))
    return result


def _tabular_names(bags):
    """Имена табличных частей из блоков полей: без повторов, в порядке объявления."""
    return [name for name, _uuid in _tabular_rows(bags)]


def _extract_tabular(header):
    """Табличные части объекта: список имён в порядке объявления."""
    return _tabular_names(_section_bags(header))


def _extract_subobjects(header, object_id):
    """Подобъекты (операции веб-сервисов, методы HTTP-сервисов, формы, команды).

    Заглушка: извлечение не реализовано, таблица meta_subobject пустая.
    Будет реализовано после исследования структуры header_json.
    """
    return []


def tabular_field_counts(header_json):
    """{имя табличной части: объявленное число полей} из meta_object.header_json.

    Счётчик берётся из блока полей заголовка, поэтому доступен и в готовой
    базе, без переизвлечения конфигурации. Секции нет в словаре — блок полей
    не распознан; значение None — счётчик не число.
    """
    try:
        header = json.loads(header_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(header, dict):
        return {}
    counts = {}
    for name, count, _uuid in _section_bags(header):
        counts.setdefault(name, count)
    return counts


# канонический uuid блока значений перечисления в заголовке объекта
ENUM_VALUES_KEY = 'bee0a08c-07eb-40c0-8544-5c364c171465'


def enum_value_count(header_json):
    """Объявленное число значений перечисления из meta_object.header_json.

    Блок значений — [ENUM_VALUES_KEY, '<count>', [записи]]; счётчик доступен
    в готовой базе без переизвлечения и позволяет отличить «значений не
    объявлено» от «значения не извлечены». None — блок не найден/не разобран
    (в т.ч. у dump-баз, где header_json хранит XML, а не скобкофайл).
    """
    try:
        header = json.loads(header_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(header, dict):
        return None
    found = []

    def walk(node):
        if isinstance(node, list):
            if (len(node) >= 2 and node[0] == ENUM_VALUES_KEY
                    and isinstance(node[1], str) and node[1].isdigit()):
                found.append(int(node[1]))
            for child in node:
                walk(child)
        elif isinstance(node, dict):
            for child in node.values():
                walk(child)

    walk(header.get('header'))
    return found[0] if found else None


def _extract_enum_values(header):
    """Значения перечисления в порядке объявления: список (имя, синоним).

    Запись значения — обёртка [["0", CORE], x], где CORE как у реквизита:
    [МАРКЕР, [флаг, флаг, uuid], ИМЯ, СИНОНИМ, …]. МАРКЕР записи значения
    бывает '0', '1', '2' или '3' — это варианты формата, а не тип объекта;
    раньше принимался только '3', из-за чего перечисления с маркерами
    '0'/'1'/'2' оставались без значений (пробел из отзыва 2026-11-12).
    Имя — CORE[2], синоним — CORE[3]; синоним None, если не задан.
    """
    result = []
    seen = set()

    def walk(node):
        if isinstance(node, dict):
            for child in node.values():
                walk(child)
            return
        if not isinstance(node, list):
            return
        if (len(node) == 2 and isinstance(node[0], list) and len(node[0]) >= 2
                and str(node[0][0]) == '0' and isinstance(node[0][1], list)
                and len(node[0][1]) >= 3
                and str(node[0][1][0]) in ('0', '1', '2', '3')
                and isinstance(node[0][1][2], str)):
            core = node[0][1]
            name = _unquote(core[2])
            if name and name not in seen:
                seen.add(name)
                result.append((name, _enum_synonym(core)))
        for child in node:
            walk(child)

    walk(header.get('header'))
    return result


def _enum_synonym(core):
    """Синоним значения перечисления из CORE[3] = [N, 'ru', 'Строка', …].

    Возвращает строку на языке ru, либо на первом доступном языке; None,
    если синоним не задан. Пустая строка трактуется как отсутствие синонима.
    """
    if len(core) < 4 or not isinstance(core[3], list):
        return None
    sl = core[3]
    fallback = None
    for i in range(1, len(sl) - 1, 2):
        lang = _unquote(sl[i])
        content = _unquote(sl[i + 1])
        if not isinstance(content, str) or not content:
            continue
        if lang == 'ru':
            return content
        if fallback is None:
            fallback = content
    return fallback


def _form_flag(raw, idx):
    """Скалярный флаг '0'/'1' записи формы на позиции idx (иначе 0)."""
    if idx < len(raw) and isinstance(raw[idx], str):
        return 1 if raw[idx] == '1' else 0
    return 0


def _form_bflag(node):
    """Булев флаг из обёртки вида ['0', ['0', ['"B"', 1], '0']] (None если нет)."""
    if isinstance(node, list):
        for x in node:
            if isinstance(x, list) and len(x) >= 2 \
                    and str(x[0]).strip('"') == 'B':
                return 1 if str(x[1]) == '1' else 0
            r = _form_bflag(x)
            if r is not None:
                return r
    return None


def _extract_form_elem(elem, resolver, parent_path=None):
    """Реквизиты/команды/параметры формы из elem.json (декодер cf).

    elem = {params, props, commands, tree, data}; запись — {name, id, raw}.
    Возвращает (attrs, commands, params):
      attrs — (name, type_str, main_attr, saved_data);
      commands — (name, action, modifies_data);
      params — (name, type_str, key_param).
    Тип реквизита — raw[5], обработчик команды — raw[8], флаги raw[10]/[11];
    у параметра тип raw[2], ключевой флаг raw[3]. Главный реквизит ссылается на
    объект-владелец формы (в cf это имя «Родитель») — разрешаем в parent_path.
    """
    attrs, commands, params = [], [], []
    for p in elem.get('props') or []:
        name = p.get('name')
        if not name:
            continue
        raw = p.get('raw') or []
        td = raw[5] if len(raw) > 5 else None
        main = _form_flag(raw, 10)
        if main and parent_path:
            # главный реквизит объектной формы — объект-владелец; у формы
            # списка главный реквизит «Список» — динамический список
            tstr = 'Ссылка' if name == 'Список' else f'Ссылка: {parent_path}'
        else:
            tstr = resolver.describe(td) if td is not None else None
        attrs.append((name, tstr, main, _form_flag(raw, 11)))
    for cm in elem.get('commands') or []:
        name = cm.get('name')
        if not name:
            continue
        raw = cm.get('raw') or []
        action = _unquote(raw[8]) if len(raw) > 8 \
            and isinstance(raw[8], str) else None
        mod = _form_bflag(raw[5]) if len(raw) > 5 else None
        commands.append((name, action, mod or 0))
    for pr in elem.get('params') or []:
        name = pr.get('name')
        if not name:
            continue
        raw = pr.get('raw') or []
        tstr = resolver.describe(raw[2]) if len(raw) > 2 else None
        params.append((name, tstr, _form_flag(raw, 3)))
    return attrs, commands, params


def _extract_form_events(header):
    """События/обработчики формы из cf-заголовка: блок [N, uuid, 'Имя', …].

    Блок несёт N пар (uuid, имя) плюс хвостовые слоты. У заимствованных
    расширением форм имя базового обработчика пустое ('""'), а обработчик
    расширения лежит в хвосте блока (отзыв LLM 2026-11-30: раньше пустое имя
    отбрасывало весь блок и привязки обработчиков не извлекались вовсе).
    Собираем ВСЕ именованные слоты блока — и пары, и хвост: строка в кавычках,
    непустая, без пробелов (uuid и числа-флаги в кавычки не завёрнуты).
    Имя события в cf отдельно не хранится, поэтому event=None; у собственных
    форм слот несёт имя события, у заимствованных — имя обработчика расширения
    (суффикс Перед/После/Вместо в имени отражает тип привязки).
    """
    events = []
    seen = set()

    def walk(node):
        if isinstance(node, list):
            if node and isinstance(node[0], str) and node[0].isdigit():
                n = int(node[0])
                if 0 < n <= 60 and len(node) >= 1 + 2 * n \
                        and isinstance(node[1], str) and RE_UUID.match(node[1]):
                    for slot in node[1:]:
                        if isinstance(slot, str) and slot.startswith('"'):
                            nm = _unquote(slot)
                            if nm and ' ' not in nm and nm not in seen:
                                seen.add(nm)
                                events.append((None, nm))
            for ch in node:
                walk(ch)
        elif isinstance(node, dict):
            for ch in node.values():
                walk(ch)

    walk(header.get('form'))
    return events


def _find_type_desc(node):
    """Первый дескриптор типа (["Pattern", …] или составной ["0", N, …])."""
    if isinstance(node, list):
        if node and str(node[0]).strip('"') == 'Pattern':
            return node
        if node and str(node[0]) == '0' and len(node) > 1 \
                and str(node[1]).isdigit():
            return node
        for ch in node:
            r = _find_type_desc(ch)
            if r is not None:
                return r
    elif isinstance(node, dict):
        for ch in node.values():
            r = _find_type_desc(ch)
            if r is not None:
                return r
    return None


def _extract_object_properties(header, stem, resolver, uuid_to_path):
    """Свойства-ссылки объекта из cf-заголовка (для object_property).

    Constant/SessionParameter — тип; DocumentJournal/Sequences/Document —
    состав (блок [0, N, ["#", uuid, ["1", uuid]]…]); ScheduledJob — MethodName
    (модуль по uuid + имя метода); FunctionalOption — Location по uuid;
    FunctionalOptionsParameter — Use; CommonCommand — CommandParameterType;
    StyleItem — цвет (BGR→#RRGGBB); WSReference/IntegrationService — адрес;
    HTTPService — RootURL; WebService — Namespace. DocumentNumerator и коды
    типов стиля, кроме Color, в cf не расшифровываются (полнее в выгрузке).
    """
    try:
        h0 = header['header'][0]
        rec = h0[1]
    except (KeyError, IndexError, TypeError):
        return []
    if not isinstance(rec, list):
        return []
    out = []
    if stem in ('Constant', 'SessionParameter'):
        td = _find_type_desc(rec)
        if td is not None:
            tstr = resolver.describe(td)
            if tstr:
                out.append(('Type', tstr))
    elif stem in ('DocumentJournal', 'Sequences', 'Document',
                  'FunctionalOptionsParameter'):
        name = {'DocumentJournal': 'RegisteredDocument', 'Sequences': 'Document',
                'Document': 'RegisterRecord',
                'FunctionalOptionsParameter': 'Use'}[stem]
        for x in rec:
            if isinstance(x, list) and len(x) > 2 and str(x[0]) == '0' \
                    and str(x[1]).isdigit():
                for entry in x[2:]:
                    if isinstance(entry, list) and len(entry) >= 3 \
                            and isinstance(entry[2], list) and len(entry[2]) >= 2:
                        path = uuid_to_path.get(entry[2][1])
                        if path:
                            out.append((name, path))
                break
    elif stem == 'ScheduledJob':
        if len(rec) > 7 and isinstance(rec[6], str) and isinstance(rec[7], str):
            mod = uuid_to_path.get(rec[6])
            method = _unquote(rec[7])
            if mod and mod.startswith('CommonModule/') and method:
                out.append(('MethodName',
                            'CommonModule.%s.%s' % (mod.split('/', 1)[1], method)))
    elif stem == 'FunctionalOption':
        if len(rec) > 2 and isinstance(rec[2], str):
            path = uuid_to_path.get(rec[2])
            if path:
                out.append(('Location', path.replace('/', '.', 1)))
    elif stem == 'CommonCommand':
        if len(rec) > 1 and isinstance(rec[1], list) and len(rec[1]) > 9:
            td = rec[1][9]
            if isinstance(td, list):
                tstr = resolver.describe(td)
                if tstr:
                    out.append(('CommandParameterType', tstr))
    elif stem == 'StyleItem':
        # rec[0] — код типа (3=Color); rec[2][3][2][0] — цвет как BGR-целое
        if str(rec[0]) == '3':
            out.append(('Type', 'Color'))
            try:
                val = int(rec[2][3][2][0])
                out.append(('Value', '#%02X%02X%02X'
                            % (val & 0xFF, (val >> 8) & 0xFF, (val >> 16) & 0xFF)))
            except (IndexError, TypeError, ValueError):
                pass
    elif stem == 'WSReference':
        if len(rec) > 1 and isinstance(rec[1], list) and rec[1] \
                and isinstance(rec[1][0], str):
            v = _unquote(rec[1][0])
            if v:
                out.append(('LocationURL', v))
    elif stem == 'IntegrationService':
        if len(rec) > 4 and isinstance(rec[4], str):
            v = _unquote(rec[4])
            if v:
                out.append(('ExternalIntegrationServiceAddress', v))
    elif stem in ('HTTPService', 'WebService'):
        if len(rec) > 1 and isinstance(rec[1], str):
            v = _unquote(rec[1])
            if v:
                out.append(('RootURL' if stem == 'HTTPService' else 'Namespace', v))
    return out


def _block_items(block):
    """Элементы блока [uuid, count, …]: обёрнутый список block[2] либо
    block[2:] (в cf встречаются оба формата вложенности)."""
    if not isinstance(block, list) or len(block) < 3:
        return []
    inner = block[2]
    if isinstance(inner, list) and inner and isinstance(inner[0], list):
        return inner
    return block[2:]


# Код HTTP-глагола в cf (поле m[2] записи метода URL-шаблона) — 0-based
# индекс английского имени в алфавитном порядке перечисления HTTPМетод.
# Сверено с XML-выгрузкой (атрибут HTTPMethod): 33 метода ЗУП_РФ и
# templateRole, коды 2=DELETE, 3=GET, 11=POST, 14=PUT подтверждены напрямую;
# остальные — по алфавитному порядку перечисления (18 значений).
_HTTP_VERB_BY_CODE = {
    '0': 'CONNECT', '1': 'COPY', '2': 'DELETE', '3': 'GET', '4': 'HEAD',
    '5': 'LOCK', '6': 'MERGE', '7': 'MKCOL', '8': 'MOVE', '9': 'OPTIONS',
    '10': 'PATCH', '11': 'POST', '12': 'PROPFIND', '13': 'PROPPATCH',
    '14': 'PUT', '15': 'TRACE', '16': 'UNLOCK', '17': 'ANY',
}


def _http_method_records(block):
    """Записи методов из блока [uuid, count, …].

    В cf встречаются два формата: плоский — элементы block[2:] как пары
    [запись, флаг]; обёрнутый — block[2] список записей. Старый _block_items
    терял 2-й и далее методы шаблона с несколькими методами (отзыв LLM
    2026-11-13: PUT/DELETE маршрутов не было в карточке).
    """
    if not isinstance(block, list) or len(block) < 3:
        return []
    if len(block) == 3 and isinstance(block[2], list) and block[2] \
            and all(isinstance(x, list) for x in block[2]):
        entries = block[2]
    else:
        entries = block[2:]
    recs = []
    for e in entries:
        if isinstance(e, list) and len(e) == 2 and isinstance(e[0], list) \
                and isinstance(e[1], str):
            recs.append(e[0])          # элемент = [запись, флаг]
        elif isinstance(e, list):
            recs.append(e)             # элемент = сама запись
    return recs


def _extract_http_methods(header):
    """Методы HTTP-сервиса из cf: (url_template, http_method, handler).

    header[0][3] — блок URL-шаблонов; группа = [ut-запись, '1', блок методов];
    шаблон = group[0][1]; запись метода m: обработчик = m[1], глагол = КОД
    m[2] (m[3][2] — имя метода, не глагол: до ревизии 13 он ошибочно
    выдавался за глагол в upper case).
    """
    try:
        utb = header['header'][0][3]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for group in utb[2:] if isinstance(utb, list) else []:
        if not isinstance(group, list) or len(group) < 3 \
                or not isinstance(group[0], list) or len(group[0]) < 2:
            continue
        template = _unquote(group[0][1])
        for m in _http_method_records(group[2]):
            if not isinstance(m, list) or len(m) < 3:
                continue
            handler = _unquote(m[1]) if isinstance(m[1], str) else None
            verb = _HTTP_VERB_BY_CODE.get(str(m[2]))
            out.append((template, verb, handler))
    return out


def _extract_webservice_operations(header):
    """Операции веб-сервиса из cf: (name, procedure_name, return_type,
    transactioned). header[0][3] — блок операций; операции сгруппированы как
    URL-шаблоны HTTP: группа = [op-запись, '1', блок параметров], op = group[0];
    имя = op[1][2], тип возврата = op[2][2] (локальное имя), Transactioned =
    op[4], обработчик = op[5]."""
    try:
        opb = header['header'][0][3]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for group in opb[2:] if isinstance(opb, list) else []:
        if isinstance(group, list) and group and isinstance(group[0], list):
            op = group[0]
        else:
            op = group
        if not isinstance(op, list) or len(op) < 6 \
                or not isinstance(op[1], list) or len(op[1]) < 3:
            continue
        name = _unquote(op[1][2])
        if not name:
            continue
        ret = None
        if isinstance(op[2], list) and len(op[2]) > 2:
            ret = _unquote(op[2][2])
        trans = 1 if str(op[4]) == '1' else 0
        proc = _unquote(op[5]) if isinstance(op[5], str) else None
        out.append((name, proc, ret, trans))
    return out


def _predef_columns(schema):
    """{colId: (тип, uuid-имя)} из узла схемы ['<n>', desc…].

    desc = [colId, nameUuid, ['"Pattern"', <тип>…], '""', '0']; у колонки с пустым
    Pattern типа нет — её занимает вложенная таблица.
    """
    columns = {}
    for desc in schema[1:] if isinstance(schema, list) else []:
        if not isinstance(desc, list) or len(desc) < 3:
            continue
        pattern = desc[2]
        ptype = None
        if (isinstance(pattern, list) and len(pattern) > 1
                and isinstance(pattern[1], list) and pattern[1]):
            ptype = _unquote(pattern[1][0])
        columns[str(desc[0])] = (ptype, _unquote(desc[1]))
    return columns


def _predef_rows(table):
    """Узел таблицы -> ({позиция: colId}, строки).

    ['2', nCols, <nCols пар (позиция, colId)>, ['1', nRows, <строки>…], …]:
    порядок значений в строке задают пары, а не номера колонок.
    """
    ncols = int(table[1])
    pos_to_col = {int(table[2 + 2 * i]): str(table[3 + 2 * i]) for i in range(ncols)}
    block = table[2 + 2 * ncols]
    return pos_to_col, block[2:2 + int(block[1])]


def _predef_cell(slots, pos_to_col, col_id):
    for pos, cid in pos_to_col.items():
        if cid == col_id and pos < len(slots):
            return slots[pos]
    return None


def _predef_uuid(value):
    """['"#"', <тип>, ['1', <uuid>]] -> uuid."""
    if isinstance(value, list) and len(value) > 2 and _unquote(value[0]) == '#':
        leaf = value[2]
        if isinstance(leaf, list) and len(leaf) > 1:
            return _unquote(leaf[1])
    return None


def _predef_str(value):
    """['"S"', '"текст"'] и ['"B"', '1'] -> значение без кавычек."""
    if isinstance(value, list) and len(value) > 1 and isinstance(value[1], str):
        return _unquote(value[1])
    return ''


def _predef_property_names(header):
    """{uuid свойства: имя} из дескрипторов ['3', ['1', '0', uuid], '"Имя"', …].

    В заголовке плана счетов так объявлены колонки табличной части «Виды субконто»:
    по uuid колонки находится её имя — «Суммовой», «Валютный», «Количественный».
    """
    names = {}

    def walk(node):
        if isinstance(node, dict):
            for child in node.values():
                walk(child)
            return
        if not isinstance(node, list):
            return
        if (len(node) >= 3 and str(node[0]) == '3' and isinstance(node[1], list)
                and len(node[1]) >= 3 and isinstance(node[2], str)):
            uuid = _unquote(node[1][2])
            name = _unquote(node[2])
            if name and len(uuid) == 36 and uuid.count('-') == 4 and uuid not in names:
                names[uuid] = name
        for child in node:
            walk(child)

    walk(header.get('header') if isinstance(header, dict) else None)
    return names


def _extract_predefined(bin_path, header=None):
    """Предопределённые элементы из 'Предустановленные данные.bin'.

    Возвращает (элементы, субконто):
      элементы — (ord, parent_ord, uuid, name, code, display), где ord — номер в
        обходе в глубину, а parent_ord None у корневого узла («Счета», «Элементы»),
        который элементом не является;
      субконто — (ord счёта, ord вида, uuid вида, 'флаг;флаг') из вложенной таблицы
        колонки с пустым Pattern.

    Номера колонок у разных типов объектов разные (план счетов с 0, ПВХ с 1), поэтому
    колонки ищутся по типу: первая '#' — uuid элемента, первые три 'S' — имя, код,
    наименование (у справочника без кода строковых колонок две — имя и наименование).
    Вторая '#' неоднозначна (у справочника — родитель, у ПВХ — тип значения) и не
    используется. Формат — страница знаний predefined-structure.
    """
    if not _vexists(bin_path):
        return [], []
    try:
        if _VIRTUAL.get() is not None:
            data = helper.brace_read_bytes(_vbytes(bin_path), os.path.basename(bin_path))
        else:
            data = helper.brace_file_read(os.path.dirname(bin_path),
                                          os.path.basename(bin_path))
        wrapper = data[0][1]
        columns = _predef_columns(wrapper[1])
        pos_to_col, top_rows = _predef_rows(wrapper[2])
    except (OSError, ValueError, IndexError, TypeError, KeyError):
        return [], []

    col_to_pos = {c: p for p, c in pos_to_col.items()}
    ordered = sorted(columns, key=lambda c: col_to_pos.get(c, len(columns)))
    uuid_col = next((c for c in ordered if columns[c][0] == '#'), None)
    text_cols = [c for c in ordered if columns[c][0] == 'S']
    nested_col = next((c for c in ordered if columns[c][0] is None), None)
    if not text_cols:
        return [], []
    # у справочника без кода строковых колонок две: имя и наименование
    if len(text_cols) >= 3:
        text_cols = text_cols[:3]
    elif len(text_cols) == 2:
        text_cols = [text_cols[0], None, text_cols[1]]
    else:
        text_cols = [text_cols[0], None, None]
    flag_names = _predef_property_names(header) if header else {}
    elements = []
    subcontos = []

    def collect_subconto(value, owner_ord):
        """Вложенная таблица ['#', <тип>, [<схема>, <таблица>, …]] — виды субконто."""
        if not isinstance(value, list) or len(value) < 3 or not isinstance(value[2], list):
            return
        payload = value[2]
        if len(payload) < 3:
            return
        try:
            scols = _predef_columns(payload[1])
            spos, srows = _predef_rows(payload[2])
        except (ValueError, IndexError, TypeError):
            return
        s_to_pos = {c: p for p, c in spos.items()}
        sordered = sorted(scols, key=lambda c: s_to_pos.get(c, len(scols)))
        suuid = next((c for c in sordered if scols[c][0] == '#'), None)
        # безымянный флаг пропускаем: его смысл не установлен
        sflags = [c for c in sordered if scols[c][0] == 'B' and scols[c][1] in flag_names]
        done = 0
        for row in srows:
            if not isinstance(row, list) or len(row) < 4 or str(row[0]) != '2':
                continue
            try:
                slots = row[3:3 + int(row[2])]
            except (TypeError, ValueError):
                continue
            flags = ';'.join(flag_names[scols[c][1]] for c in sflags
                             if _predef_str(_predef_cell(slots, spos, c)) == '1')
            subcontos.append((owner_ord, done,
                              _predef_uuid(_predef_cell(slots, spos, suuid)) if suuid else None,
                              flags or None))
            done += 1

    def walk(node, parent_ord):
        if not isinstance(node, list) or len(node) < 4 or str(node[0]) != '2':
            return
        try:
            ncols = int(node[2])
        except (TypeError, ValueError):
            return
        slots = node[3:3 + ncols]
        ord_no = len(elements)
        texts = [_predef_str(_predef_cell(slots, pos_to_col, c)) for c in text_cols]
        elements.append((ord_no, parent_ord,
                         _predef_uuid(_predef_cell(slots, pos_to_col, uuid_col))
                         if uuid_col else None,
                         texts[0], texts[1], texts[2]))
        if nested_col is not None:
            collect_subconto(_predef_cell(slots, pos_to_col, nested_col), ord_no)
        for child in node[3 + ncols:]:
            if not isinstance(child, list) or not child or str(child[0]) != '1':
                continue
            try:
                grand = child[2:2 + int(child[1])]
            except (TypeError, ValueError):
                continue
            for sub in grand:
                walk(sub, ord_no)

    for row in top_rows:
        walk(row, None)
    return elements, subcontos


def _extract_common_targets(header, uuid_to_id, own_id):
    """Объекты, к которым прикреплён общий реквизит (uuid в заголовке)."""
    flat = []
    _flatten_uuids(header, flat)
    targets = []
    seen = set()
    for uuid in flat:
        obj_id = uuid_to_id.get(uuid)
        if obj_id is not None and obj_id != own_id and obj_id not in seen:
            seen.add(obj_id)
            targets.append(obj_id)
    return targets


SCHEMA = """
CREATE TABLE source (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file TEXT NOT NULL,
    created TEXT NOT NULL,
    root_type TEXT,
    root_name TEXT,
    root_uuid TEXT,
    file_size INTEGER,
    file_sha256 TEXT,
    extractor_version TEXT,
    skipped_objects INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE meta_object (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER,
    path TEXT NOT NULL,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    uuid TEXT,
    comment TEXT,
    obj_version TEXT,
    type_ru TEXT,
    header_json TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_meta_object_path ON meta_object(source_id, path);
CREATE INDEX ix_meta_object_type ON meta_object(type);
CREATE INDEX ix_meta_object_parent ON meta_object(parent_id, ord);
CREATE INDEX ix_meta_object_uuid ON meta_object(uuid);
CREATE TABLE module (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    code_name TEXT NOT NULL,
    context TEXT,
    body TEXT
);
CREATE INDEX ix_module_object ON module(object_id);
CREATE TABLE method (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id INTEGER NOT NULL REFERENCES module(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    signature TEXT,
    is_export INTEGER NOT NULL DEFAULT 0,
    directives TEXT,
    description TEXT,
    line_start INTEGER,
    line_end INTEGER,
    body TEXT NOT NULL
);
CREATE INDEX ix_method_module ON method(module_id, ord);
CREATE INDEX ix_method_name ON method(name);
CREATE TABLE skd_query (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    query TEXT NOT NULL
);
CREATE INDEX ix_skd_query_object ON skd_query(object_id, ord);
CREATE TABLE skd_schema (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL UNIQUE REFERENCES meta_object(id) ON DELETE CASCADE,
    xml TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE TABLE xdto_import (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    namespace TEXT NOT NULL
);
CREATE INDEX ix_xdto_import_object ON xdto_import(object_id, ord);
CREATE INDEX ix_xdto_import_ns ON xdto_import(namespace);
CREATE TABLE xdto_type (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT,
    kind TEXT NOT NULL,
    base TEXT,
    base_ns TEXT,
    facets TEXT,
    enum_values TEXT
);
CREATE INDEX ix_xdto_type_object ON xdto_type(object_id, ord);
CREATE INDEX ix_xdto_type_name ON xdto_type(name);
CREATE INDEX ix_xdto_type_base_ns ON xdto_type(base_ns);
CREATE TABLE xdto_property (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type_id INTEGER REFERENCES xdto_type(id) ON DELETE CASCADE,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT,
    type TEXT,
    type_ns TEXT,
    lower_bound INTEGER,
    upper_bound INTEGER,
    nillable INTEGER,
    form TEXT,
    extra TEXT,
    nested_type_id INTEGER REFERENCES xdto_type(id) ON DELETE CASCADE
);
CREATE INDEX ix_xdto_property_type ON xdto_property(type_id, ord);
CREATE INDEX ix_xdto_property_name ON xdto_property(name);
CREATE TABLE meta_attribute (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    type_str TEXT,
    tabular TEXT,
    uuid TEXT
);
CREATE INDEX ix_meta_attribute_object ON meta_attribute(object_id, ord);
CREATE INDEX ix_meta_attribute_uuid ON meta_attribute(uuid);
CREATE TABLE meta_tabular (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    uuid TEXT
);
CREATE INDEX ix_meta_tabular_object ON meta_tabular(object_id, ord);
CREATE INDEX ix_meta_tabular_uuid ON meta_tabular(uuid);
CREATE TABLE meta_subobject (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ord INTEGER NOT NULL,
    uuid TEXT NOT NULL,
    name TEXT
);
CREATE INDEX ix_meta_subobject_object ON meta_subobject(object_id, ord);
CREATE UNIQUE INDEX ix_meta_subobject_uuid ON meta_subobject(uuid);
CREATE INDEX ix_meta_subobject_kind ON meta_subobject(kind);
CREATE TABLE attribute_ref (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attribute_id INTEGER NOT NULL REFERENCES meta_attribute(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    uuid TEXT NOT NULL,
    -- SET NULL (не CASCADE): инкрементальное обновление удаляет и вставляет
    -- объект заново — строки ссылок ДРУГИХ объектов должны выживать и
    -- переразрешаться по target_path/uuid
    object_id INTEGER REFERENCES meta_object(id) ON DELETE SET NULL,
    target_path TEXT
);
CREATE INDEX ix_attribute_ref_attr ON attribute_ref(attribute_id, ord);
CREATE INDEX ix_attribute_ref_object ON attribute_ref(object_id);
CREATE INDEX ix_attribute_ref_uuid ON attribute_ref(uuid);
CREATE INDEX ix_attribute_ref_target_path ON attribute_ref(target_path);
CREATE TABLE enum_value (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    synonym TEXT
);
CREATE INDEX ix_enum_value_object ON enum_value(object_id, ord);
-- содержимое форм (реквизиты/команды/события/параметры): form_id → meta_object
-- формы. Извлекается из макета формы (выгрузка Ext/Form.xml, cf elem.json).
CREATE TABLE form_attribute (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    type_str TEXT,
    main_attr INTEGER NOT NULL DEFAULT 0,
    saved_data INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_form_attribute_form ON form_attribute(form_id, ord);
CREATE TABLE form_command (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    action TEXT,
    modifies_data INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_form_command_form ON form_command(form_id, ord);
CREATE TABLE form_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    event TEXT,
    handler TEXT NOT NULL
);
CREATE INDEX ix_form_event_form ON form_event(form_id, ord);
CREATE TABLE form_parameter (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    type_str TEXT,
    key_param INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_form_parameter_form ON form_parameter(form_id, ord);
-- свойства-ссылки объектов: MethodName регламентного задания, Location
-- функциональной опции, тип константы/параметра сессии, составы журналов и
-- последовательностей (по строке на член). name — вид свойства, value — значение.
CREATE TABLE object_property (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    value TEXT
);
CREATE INDEX ix_object_property_object ON object_property(object_id, name);
-- методы HTTP-сервиса: URL-шаблон + глагол + обработчик (карта REST API).
CREATE TABLE http_method (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    url_template TEXT,
    http_method TEXT,
    handler TEXT
);
CREATE INDEX ix_http_method_object ON http_method(object_id, ord);
-- операции веб-сервиса: имя, метод-обработчик, тип возврата, транзакционность.
CREATE TABLE webservice_operation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT NOT NULL,
    procedure_name TEXT,
    return_type TEXT,
    transactioned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_webservice_operation_object ON webservice_operation(object_id, ord);
CREATE TABLE predefined (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    parent_ord INTEGER,
    uuid TEXT,
    name TEXT NOT NULL,
    code TEXT,
    display TEXT
);
CREATE UNIQUE INDEX ix_predefined_object ON predefined(object_id, ord);
CREATE INDEX ix_predefined_uuid ON predefined(uuid);
CREATE TABLE predefined_subconto (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    predefined_id INTEGER NOT NULL REFERENCES predefined(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    uuid TEXT,
    kind_id INTEGER REFERENCES predefined(id) ON DELETE SET NULL,
    flags TEXT
);
CREATE INDEX ix_predef_subconto ON predefined_subconto(predefined_id, ord);
CREATE TABLE common_target (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    common_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE
);
CREATE INDEX ix_common_target_common ON common_target(common_id);
CREATE INDEX ix_common_target_target ON common_target(target_id);
CREATE TABLE subsystem_content (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subsystem_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL
);
CREATE INDEX ix_subsystem_content ON subsystem_content(subsystem_id, ord);
CREATE TABLE file (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
    object_id INTEGER REFERENCES meta_object(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    data BLOB
);
CREATE INDEX ix_file_object ON file(object_id);
CREATE TABLE role_right (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    target_uuid TEXT NOT NULL,
    -- SET NULL: строки прав ДРУГИХ ролей на переустанавливаемый объект
    -- выживают и переразрешаются по target_uuid (см. dump.update)
    target_object_id INTEGER REFERENCES meta_object(id) ON DELETE SET NULL,
    target_attr_id INTEGER REFERENCES meta_attribute(id) ON DELETE SET NULL,
    target_tabular_id INTEGER REFERENCES meta_tabular(id) ON DELETE SET NULL,
    target_subobject_id INTEGER REFERENCES meta_subobject(id) ON DELETE SET NULL,
    sub_index INTEGER,
    collection_uuid TEXT,
    target_flags TEXT,
    right_uuid TEXT NOT NULL,
    value TEXT NOT NULL,
    rls_text TEXT
);
CREATE INDEX ix_role_right_role ON role_right(role_id);
CREATE INDEX ix_role_right_target ON role_right(target_uuid);
CREATE INDEX ix_role_right_object ON role_right(target_object_id);
CREATE INDEX ix_role_right_attr ON role_right(target_attr_id);
CREATE INDEX ix_role_right_right ON role_right(right_uuid);
CREATE TABLE role_rls_template (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id INTEGER NOT NULL REFERENCES meta_object(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    name TEXT,
    text TEXT
);
CREATE INDEX ix_role_rls_template_role ON role_rls_template(role_id, ord);
CREATE TABLE role_rights_state (
    role_id INTEGER PRIMARY KEY REFERENCES meta_object(id) ON DELETE CASCADE,
    version TEXT,
    parsed INTEGER NOT NULL,
    targets INTEGER NOT NULL,
    rights INTEGER NOT NULL,
    rls_templates INTEGER NOT NULL,
    error TEXT
);
CREATE TABLE dump_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    dump_dir TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE dump_file (
    path TEXT PRIMARY KEY,
    granule TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE INDEX ix_dump_file_granule ON dump_file(granule);
-- состояние гранул cf-декодированного дерева: гранула = объект верхнего
-- уровня со всем деревом (подобъекты/формы/модули), '' — корень. Отпечаток
-- по содержимому файлов гранулы; cf_update сверяет и переустанавливает только
-- изменившиеся гранулы. В dump-базах таблица пуста (там своё состояние dump_file).
CREATE TABLE cf_granule (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL
);
"""
SCHEMA += mxl.SCHEMA
SCHEMA += '\n'.join(sql + ';' for sql in _UPDATE_INDEXES)

TEXT_KINDS = ('bsl', 'html', 'htm', 'txt', 'json', 'xml', 'css', 'js')

# --- общий слой записи строк --------------------------------------------------
# Единые INSERT для обоих конвейеров: cf-путь (write_db ниже) и база из
# выгрузки в файлы (dump/build.py, dump/rights.py) вставляют строки одним и
# тем же SQL, поэтому список колонок каждой таблицы живёт здесь в одном
# экземпляре. Новая колонка схемы — правка SCHEMA и этой таблицы; тексты
# INSERT в конвейерах больше не встречаются. Порядок значений строки обязан
# совпадать со списком колонок. Таблицы xdto_* пишет общий _insert_xdto,
# dump_file/dump_state — только dump-путь (инкрементальное обновление).

INSERT_SQL = {
    **mxl.INSERT_SQL,
    'source':
        'INSERT INTO source (file, created, file_size, file_sha256,'
        ' extractor_version, skipped_objects) VALUES (?, ?, ?, ?, ?, ?)',
    'cf_granule':
        'INSERT OR REPLACE INTO cf_granule (path, sha256) VALUES (?, ?)',
    'meta_object':
        'INSERT INTO meta_object (source_id, parent_id, ord, path, type,'
        ' type_ru, name, uuid, comment, obj_version, header_json)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
    'meta_attribute':
        'INSERT INTO meta_attribute (object_id, ord, name, type_str,'
        ' tabular, uuid) VALUES (?, ?, ?, ?, ?, ?)',
    'attribute_ref':
        'INSERT INTO attribute_ref (attribute_id, ord, uuid, object_id,'
        ' target_path) VALUES (?, ?, ?, ?, ?)',
    'meta_tabular':
        'INSERT INTO meta_tabular (object_id, ord, name, uuid)'
        ' VALUES (?, ?, ?, ?)',
    'meta_subobject':
        'INSERT INTO meta_subobject (object_id, kind, ord, uuid, name)'
        ' VALUES (?, ?, ?, ?, ?)',
    'enum_value':
        'INSERT INTO enum_value (object_id, ord, name, synonym)'
        ' VALUES (?, ?, ?, ?)',
    'form_attribute':
        'INSERT INTO form_attribute (form_id, ord, name, type_str, main_attr,'
        ' saved_data) VALUES (?, ?, ?, ?, ?, ?)',
    'form_command':
        'INSERT INTO form_command (form_id, ord, name, action, modifies_data)'
        ' VALUES (?, ?, ?, ?, ?)',
    'form_event':
        'INSERT INTO form_event (form_id, ord, event, handler)'
        ' VALUES (?, ?, ?, ?)',
    'form_parameter':
        'INSERT INTO form_parameter (form_id, ord, name, type_str, key_param)'
        ' VALUES (?, ?, ?, ?, ?)',
    'object_property':
        'INSERT INTO object_property (object_id, ord, name, value)'
        ' VALUES (?, ?, ?, ?)',
    'http_method':
        'INSERT INTO http_method (object_id, ord, url_template, http_method,'
        ' handler) VALUES (?, ?, ?, ?, ?)',
    'webservice_operation':
        'INSERT INTO webservice_operation (object_id, ord, name,'
        ' procedure_name, return_type, transactioned) VALUES (?, ?, ?, ?, ?, ?)',
    'predefined':
        'INSERT INTO predefined (object_id, ord, parent_ord, uuid, name,'
        ' code, display) VALUES (?, ?, ?, ?, ?, ?, ?)',
    'predefined_subconto':
        'INSERT INTO predefined_subconto (predefined_id, ord, uuid, kind_id,'
        ' flags) VALUES (?, ?, ?, ?, ?)',
    'common_target':
        'INSERT INTO common_target (common_id, target_id) VALUES (?, ?)',
    'subsystem_content':
        'INSERT INTO subsystem_content (subsystem_id, target_id, ord)'
        ' VALUES (?, ?, ?)',
    'module':
        'INSERT INTO module (object_id, code_name, context, body)'
        ' VALUES (?, ?, ?, ?)',
    'method':
        'INSERT INTO method (module_id, ord, kind, name, signature,'
        ' is_export, directives, description, line_start, line_end, body)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
    'file':
        'INSERT INTO file (source_id, object_id, path, kind, size, data)'
        ' VALUES (?, ?, ?, ?, ?, ?)',
    'skd_query':
        'INSERT INTO skd_query (object_id, ord, query) VALUES (?, ?, ?)',
    'skd_schema':
        'INSERT INTO skd_schema (object_id, xml, sha256) VALUES (?, ?, ?)',
    'role_right':
        'INSERT INTO role_right (role_id, target_uuid, target_object_id,'
        ' target_attr_id, target_tabular_id, target_subobject_id,'
        ' sub_index, collection_uuid, target_flags,'
        ' right_uuid, value, rls_text)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
    'role_rls_template':
        'INSERT INTO role_rls_template (role_id, ord, name, text)'
        ' VALUES (?, ?, ?, ?)',
    'role_rights_state':
        'INSERT INTO role_rights_state (role_id, version, parsed, targets,'
        ' rights, rls_templates, error) VALUES (?, ?, ?, ?, ?, ?, ?)',
}


def insert_rows(conn, table, rows):
    """Пакетная вставка строк таблицы через общий SQL (`INSERT_SQL[table]`).

    Пустой список — no-op: вызывающая сторона не проверяет его сама.
    """
    if rows:
        conn.executemany(INSERT_SQL[table], rows)


def _scan_tree(root):
    """Один обход дампа: список (dirpath, [(имя файла, размер)]) в порядке os.walk.

    Заменяет три полных обхода записи (поиск объектов, предпроход модулей BSL,
    основной цикл) и os.path.getsize по каждому файлу — размер отдаёт os.scandir.
    Порядок совпадает с прежним os.walk + sorted(filenames): каталоги в порядке
    scandir, файлы по имени (от него зависят id строк в базе).
    """
    if _VIRTUAL.get() is not None:
        return _scan_tree_virtual(root)
    result = []

    def rec(dirpath):
        files = []
        dirs = []
        with os.scandir(helper.long_path(dirpath)) as it:
            for entry in it:
                if entry.is_dir():
                    if not entry.is_symlink():
                        dirs.append(entry.name)
                else:
                    files.append((entry.name, entry.stat().st_size))
        files.sort()
        result.append((dirpath, files))
        for name in sorted(dirs):
            rec(os.path.join(dirpath, name))

    rec(root)
    return result


def _scan_tree_virtual(root):
    """Снимок виртуального дерева {rel: байты} в формате _scan_tree.

    Каталоги и файлы по имени (детерминированный порядок id строк); размер —
    длина байтов (побайтово совпадает с дисковым файлом, включая CRLF).
    """
    files_by_dir = {}
    subdirs = {}
    for rel, data in _VIRTUAL.get().items():
        d, name = os.path.split(rel)
        files_by_dir.setdefault(d, []).append((name, len(data)))
        parts = d.split('/') if d else []
        for i in range(len(parts)):
            parent = '/'.join(parts[:i])
            child = '/'.join(parts[:i + 1])
            subdirs.setdefault(parent, set()).add(child)
    files_by_dir.setdefault('', [])
    result = []

    def rec(drel):
        dirpath = os.path.join(root, drel.replace('/', os.sep)) if drel else root
        result.append((dirpath, sorted(files_by_dir.get(drel, []))))
        for child in sorted(subdirs.get(drel, [])):
            rec(child)

    rec('')
    return result


def _rel_paths(tree, dump_dir):
    """{dirpath: путь от корня дампа через '/'}; корень — пустая строка."""
    rel_by_dir = {}
    for dirpath, _files in tree:
        if dirpath == dump_dir:
            rel_by_dir[dirpath] = ''
            continue
        parent_rel = rel_by_dir[os.path.dirname(dirpath)]
        name = os.path.basename(dirpath)
        rel_by_dir[dirpath] = parent_rel + '/' + name if parent_rel else name
    return rel_by_dir


def _find_objects(tree, dump_dir):
    """Возвращает {абсолютный путь каталога: имя класса}; корень — по особой логике."""
    objects = {}
    root_candidates = []
    for dirpath, files in tree:
        filenames = [f[0] for f in files]
        stems_with_id = set()
        plain_json_stems = set()
        for fn in filenames:
            if fn.endswith('.id.json'):
                stems_with_id.add(fn[:-len('.id.json')])
            elif fn.endswith('.json') and '.' not in fn[:-len('.json')]:
                plain_json_stems.add(fn[:-len('.json')])
        for stem in stems_with_id:
            if f'{stem}.json' in filenames:
                objects[dirpath] = stem
        if dirpath == dump_dir:
            for stem in sorted(plain_json_stems - stems_with_id):
                root_candidates.append(stem)
    root_stem = None
    for stem in root_candidates:
        if stem in ROOT_TYPES:
            root_stem = stem
            break
    if root_stem is None and root_candidates:
        root_stem = root_candidates[0]
    if root_stem:
        objects[dump_dir] = root_stem
    return objects


# --- виртуальное дерево стадии 3 (stream-сборка): запись читает из памяти ---
#
# При полной сборке без дискового дерева декодер отдаёт файлы потоком
# (v8/helper.payload_read); write_db получает их словарём {rel-путь: байты} и
# читает через _vbytes/_vtext/_vexists вместо диска. В инкременте cf и при
# чтении готового дампа _VIRTUAL is None — те же функции читают диск как раньше.
_VIRTUAL = ContextVar('virtual_tree', default=None)
_VIRTUAL_ROOT = ContextVar('virtual_root', default=None)


@contextmanager
def _using_virtual_tree(root, tree):
    tree_token = _VIRTUAL.set(tree)
    root_token = _VIRTUAL_ROOT.set(os.path.abspath(root))
    try:
        yield
    finally:
        _VIRTUAL_ROOT.reset(root_token)
        _VIRTUAL.reset(tree_token)


def _vrel(path):
    return os.path.relpath(path, _VIRTUAL_ROOT.get()).replace(os.sep, '/')


def _vbytes(path):
    """Байты файла дампа: из виртуального дерева (stream) или с диска.

    Отсутствие файла в виртуальном дереве даёт FileNotFoundError как open() на
    диске — чтобы состояния ошибок (например, role_rights_state.error) совпадали.
    """
    if _VIRTUAL.get() is not None:
        rel = _vrel(path)
        if rel not in _VIRTUAL.get():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT),
                                    helper.long_path(path))
        return _VIRTUAL.get()[rel]
    with open(helper.long_path(path), 'rb') as f:
        return f.read()


def _vexists(path):
    if _VIRTUAL.get() is not None:
        return _vrel(path) in _VIRTUAL.get()
    return os.path.isfile(helper.long_path(path))


def _vtext(path):
    """Текст файла с универсальными переводами строк — как чтение в текстовом
    режиме (utf-8-sig → windows-1251 → utf-8 replace)."""
    raw = _vbytes(path)
    for encoding in ('utf-8-sig', 'windows-1251'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode('utf-8', errors='replace')
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _read_json(path):
    # байты + loads быстрее json.load через TextIOWrapper: заголовков в дампе
    # десятки тысяч (УНФ — 23 513 объекта, 322 МБ JSON)
    return json.loads(_vbytes(path))


def _read_header(path):
    """Заголовок объекта и его текст для meta_object.header_json.

    Компактный дамп — это ровно тот текст, который дала бы повторная сериализация
    заголовка (те же разделители и ensure_ascii=False), поэтому 114 МиБ заголовков
    УНФ не нужно сериализовать второй раз (1.8 с). Некомпактный текст (с переводами
    строк) не подходит — тогда колонку пишет json.dumps, как раньше.
    """
    text = _vbytes(path).decode('utf-8')
    return json.loads(text), (None if '\n' in text else text)


RE_ID_UUID = re.compile(rb'"uuid"\s*:\s*"([^"]*)"')


def _read_id_uuid(path):
    """uuid из <Класс>.id.json: файл — одна пара ключ-значение, разбор JSON лишний."""
    raw = _vbytes(path)
    found = RE_ID_UUID.search(raw)
    if found:
        return found.group(1).decode('utf-8')
    return _read_json(path).get('uuid')


def _read_text(path):
    return _vtext(path)


def _flatten_uuids(node, out):
    if isinstance(node, list):
        for item in node:
            _flatten_uuids(item, out)
    elif isinstance(node, dict):
        for item in node.values():
            _flatten_uuids(item, out)
    elif isinstance(node, str) and RE_UUID.match(node):
        out.append(node)


def _uuid_first_index(header):
    flat = []
    _flatten_uuids(header, flat)
    index = {}
    for pos, value in enumerate(flat):
        index.setdefault(value, pos)
    return index


def _header_alias_uuids(header):
    """Ведущие скалярные uuid записи заголовка header[0][1] (до первого списка).

    Это собственные идентификаторы объекта в разных пространствах (внутренний,
    ссылочный, прав и т.д.). Ссылки реквизитов конфигураций новых платформ
    адресуют объект НЕ по uuid из .id.json, а по одному из этих uuid (у
    Catalog/Document — rec[3], у Enum — rec[1], …). Без них как alias ссылки
    не разрешаются: на ЗУП_РФ так оставались неразрешёнными 94% ссылок.
    Нулевой uuid-заполнитель пропускаем. Коллизий между объектами нет
    (проверено на ЗУП/БП/УНФ: каждый алиас принадлежит ровно одному объекту).
    """
    try:
        rec = header['header'][0][1]
    except (KeyError, IndexError, TypeError):
        return []
    if not isinstance(rec, list):
        return []
    out = []
    for x in rec[1:]:
        if isinstance(x, str) and RE_UUID.match(x):
            if x != '00000000-0000-0000-0000-000000000000':
                out.append(x)
        else:
            break
    return out


def _common_module_context(header):
    """Контекст выполнения общего модуля по флагам записи заголовка."""
    try:
        rec = header['header'][0][1]
        flags = [x for x in rec[2:] if not isinstance(x, list)]
        if len(flags) < 8:
            return None
    except (KeyError, IndexError, TypeError):
        return None
    names = []
    if flags[1] == '1':
        names.append('Сервер')
    if flags[2] == '1':
        names.append('Внешнее соединение')
    if flags[0] == '1':
        names.append('Клиент (обычное приложение)')
    if flags[5] == '1':
        names.append('Клиент (управляемое приложение)')
    if flags[7] == '1':
        names.append('Вызов сервера')
    if flags[4] == '1':
        names.append('Глобальный')
    if flags[6] in ('1', '2'):
        names.append('Повторное использование')
    return ','.join(names) or None


RE_SKD_QUERY = re.compile(r'<query\b[^>]*>(.*?)</query>', re.S)


def _extract_skd_queries(path):
    """Извлекает тексты запросов из макета схемы компоновки данных (XML в .bin).

    Возвращает список строк запросов или None, если файл не является СКД.
    """
    try:
        raw = _vbytes(path)
    except (OSError, KeyError):
        return None
    return _extract_skd_queries_raw(raw)


def _extract_skd_queries_raw(raw):
    """Тексты запросов СКД из байтов макета (общий код cf и dump)."""
    if b'<?xml' not in raw or b'<query' not in raw:
        return None
    text = raw[raw.find(b'<?xml'):].decode('utf-8', errors='replace')
    queries = [xml.sax.saxutils.unescape(m).strip()
               for m in RE_SKD_QUERY.findall(text)]
    queries = [q for q in queries if q]
    return queries or None


# Канонический открывающий тег схемы СКД с декларациями пространств имён —
# таким его ожидает skd-1c-builder (Schema). В cf схема лежит внутри обёртки
# <SchemaFile> как <dataCompositionSchema> (строчная) без этих деклараций,
# поэтому при извлечении cf-схема оборачивается в этот тег. Константа своя
# (stdlib-only), а не из skd_builder — сборщик не зависит от внешнего пакета.
_SKD_CANON_ROOT = (
    '<DataCompositionSchema xmlns="http://v8.1c.ru/8.1/data-composition-system/schema"'
    ' xmlns:dcscom="http://v8.1c.ru/8.1/data-composition-system/common"'
    ' xmlns:dcscor="http://v8.1c.ru/8.1/data-composition-system/core"'
    ' xmlns:dcsset="http://v8.1c.ru/8.1/data-composition-system/settings"'
    ' xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:v8ui="http://v8.1c.ru/8.1/data/ui"'
    ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
    ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">')
_RE_SKD_INNER = re.compile(r'<dataCompositionSchema\b[^>]*>(.*?)</dataCompositionSchema>', re.S)


def _extract_skd_schema(raw):
    """Полный XML схемы СКД (DataCompositionSchema) из байтов макета или None.

    Ревизия 18: схема хранится целиком, чтобы читаться из базы без папки
    выгрузки. Два источника:
    - выгрузка: корень <DataCompositionSchema> — берётся как есть;
    - cf: обёртка <SchemaFile> с <dataCompositionSchema> (строчная) внутри и
      бинарным заголовком — извлекается первая непустая внутренняя схема и
      оборачивается в канонический тег с декларациями пространств имён.
    BOM и бинарный заголовок отсекаются, переводы строк нормализуются (CRLF→LF).
    Представление cf и dump различается (как header_json) — паритет сравнивает
    покрытие объектов, а не байты XML.
    """
    if b'<DataCompositionSchema' in raw:
        start = raw.find(b'<?xml')
        if start < 0:
            start = raw.find(b'<DataCompositionSchema')
        end = raw.rfind(b'</DataCompositionSchema>')
        if end < start:
            return None
        text = raw[start:end + len(b'</DataCompositionSchema>')] \
            .decode('utf-8', errors='replace')
        return text.replace('\r\n', '\n').replace('\r', '\n')
    if b'<dataCompositionSchema' in raw:
        start = raw.find(b'<?xml')
        text = raw[start if start >= 0 else 0:].decode('utf-8', errors='replace')
        m = _RE_SKD_INNER.search(text)
        if not m:
            return None
        return (_SKD_CANON_ROOT + m.group(1) + '</DataCompositionSchema>') \
            .replace('\r\n', '\n').replace('\r', '\n')
    return None


def _insert_skd_schema(conn, object_id, raw, stats):
    """Пишет полный XML схемы СКД (ревизия 18); True, если схема записана."""
    xml = _extract_skd_schema(raw)
    if xml is None:
        return False
    sha = hashlib.sha256(xml.encode('utf-8')).hexdigest()
    conn.execute(INSERT_SQL['skd_schema'], (object_id, xml, sha))
    stats['skd_schema'] = stats.get('skd_schema', 0) + 1
    return True


def _insert_xdto_props(conn, object_id, type_id, props, stats):
    """Пишет свойства типа; type_id None — свойства уровня самого пакета."""
    for ord_no, prop in enumerate(props):
        nested_id = (_insert_xdto_type(conn, object_id, ord_no,
                                       prop['nested'], stats)
                     if prop['nested'] is not None else None)
        conn.execute(
            'INSERT INTO xdto_property (type_id, object_id, ord, name, type,'
            ' type_ns, lower_bound, upper_bound, nillable, form, extra,'
            ' nested_type_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (type_id, object_id, ord_no, prop['name'], prop['type'],
             prop['type_ns'], prop['lower_bound'], prop['upper_bound'],
             prop['nillable'], prop['form'], prop['extra'], nested_id))
        stats['xdto_properties'] += 1


def _insert_xdto_type(conn, object_id, ord_no, item, stats):
    """Пишет тип пакета XDTO и его свойства; возвращает id типа.

    Вложенный анонимный тип пишется раньше свойства-владельца: на него
    ссылается nested_type_id. Пакеты небольшие, поэтому вставка построчная.
    """
    type_id = conn.execute(
        'INSERT INTO xdto_type (object_id, ord, name, kind, base, base_ns,'
        ' facets, enum_values) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (object_id, ord_no, item['name'], item['kind'], item['base'],
         item['base_ns'], item['facets'], item['values'])).lastrowid
    stats['xdto_types'] += 1
    _insert_xdto_props(conn, object_id, type_id, item['props'], stats)
    return type_id


def _insert_xdto(conn, object_id, package, stats):
    """Пишет состав пакета XDTO: импорты, типы и свойства уровня пакета."""
    for ord_no, namespace in enumerate(package['imports']):
        conn.execute('INSERT INTO xdto_import (object_id, ord, namespace)'
                     ' VALUES (?, ?, ?)', (object_id, ord_no, namespace))
    for ord_no, item in enumerate(package['types']):
        _insert_xdto_type(conn, object_id, ord_no, item, stats)
    _insert_xdto_props(conn, object_id, None, package['props'], stats)


# Разбор модулей масштабируется примерно до 8 процессов: дальше накладные
# расходы на spawn и передачу тел методов через IPC превышают выигрыш.
MAX_PARSE_WORKERS = 8


def _parse_bsl_worker(path):
    """Разбор модуля в рабочем процессе пула (данные остаются на диске)."""
    return parse_methods(_read_text(path))


def _parse_bsl_text_worker(text):
    """Разбор модуля по тексту (stream-сборка: тела передаются через IPC)."""
    return parse_methods(text)


def parse_bsl_modules(paths, workers):
    """Разбирает все переданные модули в одном пуле и сохраняет их порядок."""
    if _VIRTUAL.get() is not None:
        worker = _parse_bsl_text_worker
        inputs = [_vtext(path) for path in paths]
    else:
        worker = _parse_bsl_worker
        inputs = paths
    pool_size = min(workers, MAX_PARSE_WORKERS, len(inputs))
    if pool_size < 2:
        return list(map(worker, inputs))
    import multiprocessing
    with multiprocessing.get_context('spawn').Pool(pool_size) as pool:
        return pool.map(worker, inputs, chunksize=max(1, len(inputs) // (pool_size * 8)))


# Индекс именно по телам МЕТОДОВ: module.body — это модуль минус код методов
# (bsl_parser.parse_methods), поэтому индекс по телам модулей не покрыл бы
# содержимое методов и молча обнулил бы выдачу find_methods.
FTS_TABLE = 'method_fts'

# Индекс живёт в приставных файлах-шардах `<база>.fts\0.db…`, а не в файле базы.
# Сборка упирается в токенизацию (УНФ, 262 МБ тел — 49.1 с одним процессом), в один
# файл SQLite пишет только один процесс, а слияние готовых шардов стоит как сборка
# (47.9 с: строки при переносе токенизируются заново) — поэтому один файл и
# параллельная сборка несовместимы. Шарды по `id % N`: 2 → 25.8 с, 4 → 12.8 с,
# 8 → 7.5 с (6.5x), размер индекса +2.6%, выдача MATCH та же. База остаётся одним
# файлом и без индекса работоспособна — поиск по телам уходит на body_has (~0.3 с).
# Замеры: `_tmp\probe_fts_shards.py`, page `fts5-method-body`.
FTS_DIR_SUFFIX = '.fts'
MAX_FTS_SHARDS = 16


def fts_dir(db_path):
    """Каталог приставных файлов FTS-индекса: `<база>.fts`."""
    return os.path.abspath(db_path) + FTS_DIR_SUFFIX


def fts_shard_paths(db_path):
    """Файлы шардов по порядку номеров; пустой список — индекса нет.

    Состав берётся из манифеста (`files` — схема с поколениями: сборка для
    работающего сервера не может перезаписать открытые им файлы, поэтому каждый
    rebuild пишет шарды нового поколения `g<N>_<k>.db`). Манифесты прежней
    схемы без `files` читаются по числовым именам `<k>.db`.
    """
    d = fts_dir(db_path)
    if not os.path.isdir(d):
        return []
    info = _read_fts_manifest(d)
    if info is not None and isinstance(info.get('files'), list):
        return [os.path.join(d, n) for n in info['files']]
    names = [n for n in os.listdir(d) if n.endswith('.db') and n[:-3].isdigit()]
    names.sort(key=lambda n: int(n[:-3]))
    return [os.path.join(d, n) for n in names]


def _read_fts_manifest(d):
    manifest = os.path.join(d, 'index.json')
    if not os.path.isfile(manifest):
        return None
    try:
        with open(manifest, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def drop_fts_index(db_path):
    """Удаляет приставной FTS-индекс базы (каталог `<база>.fts` целиком)."""
    d = fts_dir(db_path)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def fts_index_info(db_path):
    """Манифест приставного индекса или None, если индекса нет/он неполный.

    Манифест `index.json` пишется последним, поэтому его отсутствие означает
    прерванную сборку, а отсутствующие файлы шардов — частично удалённый
    индекс. В обоих случаях сервер обязан искать через body_has, а не молча
    возвращать часть выдачи.

    :return: {'shards': N, 'methods': M, 'created': iso[, 'generation': G,
        'files': [...]]} или None
    """
    d = fts_dir(db_path)
    info = _read_fts_manifest(d)
    if info is None:
        return None
    if isinstance(info.get('files'), list):
        if not all(os.path.isfile(os.path.join(d, n)) for n in info['files']):
            return None
    elif len(fts_shard_paths(db_path)) != int(info.get('shards', -1)):
        return None
    return info


def _build_fts_shard(args):
    """Сборка одного шарда; рабочий процесс пула. База открывается read-only."""
    db_path, shard_path, part, total = args
    if os.path.exists(shard_path):
        os.remove(shard_path)
    src_uri = 'file:' + os.path.abspath(db_path).replace(os.sep, '/') + '?mode=ro'
    conn = sqlite3.connect(src_uri, uri=True)
    try:
        conn.execute('PRAGMA synchronous=OFF')
        conn.execute('PRAGMA cache_size=-65536')
        conn.execute('ATTACH DATABASE ? AS dst', (shard_path,))
        conn.execute(f'CREATE VIRTUAL TABLE dst.{FTS_TABLE}'
                     ' USING fts5(body, tokenize=trigram)')
        conn.execute('BEGIN')
        # rowid = method.id во всех шардах, поэтому части не пересекаются и
        # объединение выдачи не требует перенумерации
        conn.execute(f'INSERT INTO dst.{FTS_TABLE}(rowid, body)'
                     f' SELECT id, body FROM main.method WHERE id % {total} = {part}')
        conn.commit()
    finally:
        conn.close()
    return shard_path


def build_fts_index(db_path, workers=1):
    """Строит (перестраивает) приставной FTS-индекс базы; возвращает число методов.

    Отдельная команда для извлечения с --no-fts: на УНФ индекс дороже самой записи
    (49.1 с одним процессом, 7.5 с в 8 шардов), и его можно собрать позже, не
    переизвлекая конфигурацию. Индекс прежней схемы (таблица `method_fts` внутри
    базы) при пересборке удаляется: это производные данные, и две схемы сразу не
    нужны.

    Пересборка у работающего MCP-сервера: сервер держит шарды открытыми, а Windows
    не даёт перезаписать/удалить открытый файл, поэтому шарды пишутся ПОКОЛЕНИЯМИ
    (`g<N>_<k>.db`): новое поколение создаётся рядом, манифест переключается на
    него последним, а файлы прежних поколений удаляются best-effort (заблокированные
    сервером доживут до следующей пересборки). Сервер при смене `PRAGMA
    data_version` перечитывает манифест и переоткрывает шарды.

    :param db_path: путь к базе знаний
    :param workers: число процессов сборки (1 — последовательно, без пула)
    """
    conn = sqlite3.connect(db_path)
    try:
        try:
            conn.execute('SELECT id FROM method LIMIT 1')
        except sqlite3.Error:
            raise ValueError(f'это не база знаний confdb (нет таблицы method): {db_path}')
        methods = conn.execute('SELECT COUNT(*) FROM method').fetchone()[0]
        conn.execute(f'DROP TABLE IF EXISTS {FTS_TABLE}')
        conn.commit()
    finally:
        conn.close()

    d = fts_dir(db_path)
    prev = _read_fts_manifest(d) if os.path.isdir(d) else None
    generation = int((prev or {}).get('generation', 0)) + 1
    os.makedirs(helper.long_path(d), exist_ok=True)
    names = [f'g{generation}_{k}.db' for k in
             range(max(1, min(int(workers or 1), MAX_FTS_SHARDS, max(methods, 1))))]
    shards = len(names)
    tasks = [(db_path, os.path.join(d, n), k, shards)
             for k, n in enumerate(names)]
    if shards > 1:
        import multiprocessing
        mp_ctx = multiprocessing.get_context('spawn')
        with mp_ctx.Pool(shards) as pool:
            pool.map(_build_fts_shard, tasks)
    else:
        _build_fts_shard(tasks[0])
    # манифест — последним: пока его нет, индекс считается неполным
    # (fts_index_info) и поиск идёт через body_has
    with open(os.path.join(d, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump({'shards': shards, 'methods': methods,
                   'generation': generation, 'files': names,
                   'created': datetime.now().isoformat(timespec='seconds')}, f)
    # файлы прежних поколений — best-effort: заблокированные открытыми
    # соединениями сервера пропускаются (Windows), их подберёт следующая сборка
    keep = set(names) | {'index.json'}
    for fn in os.listdir(d):
        if fn not in keep:
            try:
                os.unlink(os.path.join(d, fn))
            except OSError:
                pass
    return methods


_ROLE_RIGHT_SQL = INSERT_SQL['role_right']
_ROLE_STATE_SQL = INSERT_SQL['role_rights_state']


def _flag_token(value):
    """Один флаг записи цели как текст: блок ['-12', uuid] -> '-12:uuid'."""
    if isinstance(value, (list, tuple)):
        return ':'.join(str(item) for item in value)
    return str(value)


def _target_flags(target):
    """Флаги записи цели дословно ('0/1'); None — в записи их нет.

    Смысл флагов не подтверждён, поэтому они хранятся как есть и не печатаются
    без нужды. Хранить их обязывает счётчик целей: один и тот же uuid встречается
    в роли несколько раз с разными флагами, и без них цели сливаются в одну
    (у УНФ так терялись 4 цели роли ДобавлениеИзменениеВозвратовПоставщикам —
    7335 в файле против 7331 различимых). Флаг бывает и вложенным блоком
    ['-K', uuid] — вторая ступень адресации внутри цели (8 строк у той же роли),
    поэтому блок раскладывается через ':', а не печатается как список Python.
    """
    if target.flag_a is None and target.flag_b is None:
        return None
    return '/'.join(_flag_token(value) for value in (target.flag_a, target.flag_b))


def build_infos(dump_dir, tree, rel_by_dir, objects, headers=None):
    """Сведения об объектах дерева stage 3: заголовок, uuid, родитель, ord.

    Общий первый проход полной записи (write_db) и инкрементального
    обновления cf (cf_update): состав и порядок infos одинаковы, поэтому
    строки объектов совпадают между сборкой и переустановкой гранул.
    """
    files_of = dict(tree)
    infos = {}
    for dirpath in sorted(objects, key=lambda d: d.count(os.sep)):
        stem = objects[dirpath]
        rel = rel_by_dir[dirpath]
        if headers is not None:
            stem, uuid, header_text = headers[rel]
            header = json.loads(header_text)
        else:
            header, header_text = _read_header(os.path.join(dirpath, f'{stem}.json'))
            id_name = f'{stem}.id.json'
            # состав каталога уже есть в снимке обхода — os.path.isfile не нужен
            if any(fn == id_name for fn, _size in files_of[dirpath]):
                uuid = _read_id_uuid(os.path.join(dirpath, id_name))
            else:
                # у корня нет .id.json, а заголовок несёт два uuid:
                # 'uuid' — внутренний uuid файла контейнера, 'file_uuid' —
                # uuid метаданных Configuration. Права ролей адресуют цель
                # вторым, и корень dump-базы носит именно его — в базу
                # попадает file_uuid (паритет cf/dump, права на конфигурацию
                # разрешаются в корневой объект)
                uuid = header.get('file_uuid') or header.get('uuid')
        parent_rel = None
        parent_dir = os.path.dirname(dirpath)
        while parent_dir and parent_dir.startswith(dump_dir):
            candidate = rel_by_dir.get(parent_dir)
            if candidate is not None and candidate in infos:
                parent_rel = candidate
                break
            parent_dir = os.path.dirname(parent_dir)
        infos[rel] = dict(dirpath=dirpath, stem=stem, uuid=uuid,
                          name=header.get('name') or os.path.basename(dirpath),
                          header=header, header_text=header_text,
                          parent_rel=parent_rel)
    # ord: позиция uuid объекта в заголовке родителя (корня — в заголовке корня)
    uuid_index_cache = {}
    for rel, info in infos.items():
        parent_rel = info['parent_rel']
        parent_header = infos[parent_rel]['header'] if parent_rel is not None else None
        if parent_header is None or not info['uuid']:
            info['ord'] = None
            continue
        if parent_rel not in uuid_index_cache:
            uuid_index_cache[parent_rel] = _uuid_first_index(parent_header)
        info['ord'] = uuid_index_cache[parent_rel].get(info['uuid'])
    return infos


def granule_of(rel):
    """Гранула cf-дерева: объект верхнего уровня со всем деревом; '' — корень."""
    if not rel:
        return ''
    return '/'.join(rel.split('/')[:2])


def granule_fingerprints(dump_dir, tree, rel_by_dir):
    """Отпечатки гранул по содержимому файлов (sorted rel-путь + sha256 файла).

    Основа инкрементального обновления cf: гранула изменилась, если изменился
    любой её файл (заголовок, модуль, макет, права…). Хэши считаются потоково.
    """
    from ..extract import file_sha256
    virtual = _VIRTUAL.get()
    per = {}
    for dirpath, files in tree:
        rel = rel_by_dir[dirpath]
        granule = granule_of(rel)
        prefix = rel + '/' if rel else ''
        for fn, _size in files:
            per.setdefault(granule, []).append(
                (prefix + fn, None if virtual is not None else os.path.join(dirpath, fn)))
    out = {}
    for granule, items in per.items():
        digest = hashlib.sha256()
        for rel_file, full in sorted(items):
            digest.update(rel_file.encode('utf-8'))
            digest.update(b'\0')
            if virtual is not None:
                digest.update(hashlib.sha256(virtual[rel_file]).hexdigest().encode('ascii'))
            else:
                digest.update(file_sha256(full).encode('ascii'))
            digest.update(b'\n')
        out[granule] = digest.hexdigest()
    return out


def collect_object_rows(info, obj_id, resolver, uuid_to_id, uuid_to_path):
    """Строки содержимого одного объекта по заголовку и файлам каталога.

    Общий проход полной записи (write_db) и инкрементальной переустановки
    гранул cf (cf_update): {таблица: [строки]} плюс 'subconto_raw' — привязки
    субконто до разрешения kind_id (второй проход полной записи либо
    глобальный relink при обновлении).
    """
    rows = {'meta_tabular': [], 'meta_subobject': [], 'enum_value': [],
            'common_target': [], 'predefined': [], 'form_attribute': [],
            'form_command': [], 'form_event': [], 'form_parameter': [],
            'object_property': [], 'http_method': [], 'webservice_operation': [],
            'subconto_raw': []}
    tabular = info.get('tabular')
    if tabular is None:
        # полный проход write_db уже посчитал ТЧ из bags реквизитов;
        # инкрементальная переустановка считает их здесь
        tabular = _tabular_rows(_section_bags(info['header']))
    for ord_no, (name, uuid) in enumerate(tabular):
        rows['meta_tabular'].append((obj_id, ord_no, name, uuid))
    # подобъекты: заглушка, извлечение будет реализовано позже
    for kind, sub_name, sub_uuid in _extract_subobjects(info['header'], obj_id):
        rows['meta_subobject'].append(
            (obj_id, kind, len(rows['meta_subobject']), sub_uuid, sub_name))
    if info['stem'] == 'Enum':
        for ord_no, (name, syn) in enumerate(_extract_enum_values(info['header'])):
            rows['enum_value'].append((obj_id, ord_no, name, syn))
    elif info['stem'] == 'CommonAttribute':
        for target in _extract_common_targets(info['header'], uuid_to_id, obj_id):
            rows['common_target'].append((obj_id, target))
    elif info['stem'].endswith('Form'):
        # содержимое формы: реквизиты/команды/параметры из elem.json,
        # события — из заголовка формы
        elem_path = os.path.join(info['dirpath'], f'{info["stem"]}.elem.json')
        if _vexists(elem_path):
            try:
                elem = json.loads(_vbytes(elem_path).decode('utf-8'))
            except (OSError, ValueError, KeyError):
                elem = None
            if elem:
                fa, fc, fp = _extract_form_elem(elem, resolver, info['parent_rel'])
                for o, row in enumerate(fa):
                    rows['form_attribute'].append((obj_id, o) + row)
                for o, row in enumerate(fc):
                    rows['form_command'].append((obj_id, o) + row)
                for o, row in enumerate(fp):
                    rows['form_parameter'].append((obj_id, o) + row)
        for o, (ev, h) in enumerate(_extract_form_events(info['header'])):
            rows['form_event'].append((obj_id, o, ev, h))
    if info['stem'] in ('Constant', 'SessionParameter', 'DocumentJournal',
                        'Sequences', 'ScheduledJob', 'FunctionalOption',
                        'Document', 'FunctionalOptionsParameter',
                        'CommonCommand', 'StyleItem', 'WSReference',
                        'IntegrationService', 'HTTPService', 'WebService'):
        for o, (n, v) in enumerate(_extract_object_properties(
                info['header'], info['stem'], resolver, uuid_to_path)):
            rows['object_property'].append((obj_id, o, n, v))
    if info['stem'] == 'HTTPService':
        for o, row in enumerate(_extract_http_methods(info['header'])):
            rows['http_method'].append((obj_id, o) + row)
    elif info['stem'] == 'WebService':
        for o, row in enumerate(_extract_webservice_operations(info['header'])):
            rows['webservice_operation'].append((obj_id, o) + row)
    elements, subcontos = _extract_predefined(
        os.path.join(info['dirpath'], 'Предустановленные данные.bin'),
        info['header'])
    for element in elements:
        rows['predefined'].append((obj_id,) + element)
    for subconto in subcontos:
        rows['subconto_raw'].append((obj_id,) + subconto)
    return rows


def _role_right_rows(conn, role_id, role_dir, resolver, stats):
    """Права одной роли: (right_params, tmpl_params, state_params).

    Общий проход полной записи (_write_role_rights) и инкрементального
    обновления cf: разбор `Role/<имя>/Role.0.c1brace` и разрешение целей по
    uuid общим резолвером. Сбой разбора одной роли не прерывает запись.
    """
    try:
        if _VIRTUAL.get() is not None:
            parsed = rights.parse_role_file(
                role_dir, raw=_vbytes(os.path.join(role_dir, 'Role.0.c1brace')))
        else:
            parsed = rights.parse_role_file(role_dir)
    except Exception as err:  # noqa: BLE001
        stats['role_rights_failed'] += 1
        return [], [], [(role_id, None, 0, 0, 0, 0, str(err)[:300])]
    right_params = []
    for target, entry in parsed.entries():
        obj_id, attr_id, tab_id, sub_id = resolver.resolve_uuid(target.uuid)
        right_params.append((role_id, target.uuid, obj_id, attr_id, tab_id,
                             sub_id,
                             target.sub_index, target.collection_uuid,
                             _target_flags(target), entry.right_uuid,
                             entry.value, entry.rls_text))
    tmpl_params = [(role_id, o, name, text)
                   for o, (name, text) in enumerate(parsed.rls_templates)]
    state_params = [(role_id, parsed.version, 1, len(parsed.targets),
                     len(right_params), len(parsed.rls_templates), None)]
    stats['role_rights'] += len(right_params)
    stats['role_rls_templates'] += len(parsed.rls_templates)
    return right_params, tmpl_params, state_params


def _write_role_rights(conn, dump_dir, stats):
    """Права ролей из `Role/<имя>/Role.0.c1brace` — в role_right/role_rls_template.

    Файл прав не входит в поток заголовков и остальной записью не читается,
    поэтому разбирается отдельно (`confdb.rights`) и уже после объектов: нужны
    id ролей и разрешение целей по uuid (`rights.TargetResolver.resolve_uuid`,
    общий с dump-путём резолвер). Хранятся только ЯВНЫЕ записи (sparse):
    отсутствие строки означает «право не задано», а не «запрещено».

    `role_rights_state` различает два случая, которые иначе неотличимы:
    parsed=0 — данные недоступны (файла нет или он не разобрался, причина в
    `error`), parsed=1 при rights=0 — права роли действительно не заданы
    (например, старые версии формата 8/9). Сбой разбора одной роли не прерывает
    запись всей базы.
    """
    resolver = rights.TargetResolver(conn)
    right_params = []
    tmpl_params = []
    state_params = []
    roles = conn.execute(
        "SELECT id, path FROM meta_object WHERE type='Role' ORDER BY id").fetchall()
    for role_id, path in roles:
        role_dir = os.path.join(dump_dir, *path.split('/'))
        rp, tp, sp = _role_right_rows(conn, role_id, role_dir, resolver, stats)
        right_params.extend(rp)
        tmpl_params.extend(tp)
        state_params.extend(sp)
        if len(right_params) >= 20000:
            conn.executemany(_ROLE_RIGHT_SQL, right_params)
            right_params.clear()
    conn.executemany(_ROLE_RIGHT_SQL, right_params)
    insert_rows(conn, 'role_rls_template', tmpl_params)
    conn.executemany(_ROLE_STATE_SQL, state_params)


def write_db(dump_dir, db_path, *, source_file=None, source_sha256=None,
             source_size=None, store_blobs=False, workers=1,
             build_fts=True, headers_dir=None, virtual_tree=None, skipped_objects=0):
    """Пишет дамп стадии 3 в SQLite. Возвращает статистику.

    `virtual_tree` — {rel-путь через '/': байты файла} виртуального дерева
    (stream-сборка: декодер отдал файлы потоком, диска стадии 3 нет). Тогда
    dump_dir — лишь корень для rel-путей, каталог на диске не нужен. Без
    virtual_tree читается дисковый каталог dump_dir (или поток headers_dir).
    """
    with _using_virtual_tree(dump_dir, virtual_tree):
        return _write_db_impl(dump_dir, db_path, source_file=source_file,
                              source_sha256=source_sha256, source_size=source_size,
                              store_blobs=store_blobs, workers=workers,
                              build_fts=build_fts, headers_dir=headers_dir,
                              skipped_objects=skipped_objects)


def _write_db_impl(dump_dir, db_path, *, source_file=None, source_sha256=None,
                   source_size=None, store_blobs=False, workers=1,
                   build_fts=True, headers_dir=None, skipped_objects=0):
    """Пишет дамп каталога stage 3 в SQLite. Возвращает статистику.

    :param dump_dir: каталог результата декодера (стадия 3)
    :param db_path: файл SQLite (существующий перезаписывается)
    :param source_file: путь к исходному .cf/.cfe/.epf (для таблицы source)
    :param source_sha256: отпечаток исходного файла — по нему повторное
        извлечение той же конфигурации видно до распаковки (`extract.same_source`)
    :param source_size: размер исходного файла в байтах
    :param store_blobs: хранить бинарные файлы (image/bin) как BLOB
    :param workers: число процессов для разбора модулей BSL (1 — последовательно)
    :param build_fts: строить FTS5-индекс по телам методов — приставные файлы
        `<база>.fts\0.db…`, по одному на процесс (`workers`). На УНФ это дороже
        самой записи (7.5 с в 8 шардов против 23 с записи); без индекса база
        рабочая (поиск по телам идёт через body_has), индекс собирается позже —
        `confdb fts <db>`
    :param headers_dir: каталог потока заголовков декодера (helper.sink_put).
        Когда он задан, заголовки объектов берутся оттуда, а не из 47 тысяч
        файлов <Класс>.json и <Класс>.id.json дампа — на УНФ это 6 с из 27
    """
    dump_dir = os.path.abspath(dump_dir)
    if _VIRTUAL.get() is None and not os.path.isdir(dump_dir):
        raise FileNotFoundError(dump_dir)
    if os.path.isdir(db_path):
        raise ValueError(f'Путь БД указывает на каталог: {db_path}')
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(helper.long_path(parent), exist_ok=True)
    if os.path.exists(db_path):
        os.remove(db_path)
    # приставной индекс — производные данные ПЕРЕЗАПИСЫВАЕМОЙ базы: без его
    # очистки сборка с --no-fts оставила бы серверу шарды от прошлой базы
    drop_fts_index(db_path)

    # снимок обхода один на все проходы записи (поиск объектов, предпроход BSL,
    # основной цикл): дамп УНФ — 26 107 каталогов и 73 537 файлов
    tree = _scan_tree(dump_dir)
    rel_by_dir = _rel_paths(tree, dump_dir)
    headers = helper.sink_read(headers_dir) if headers_dir else None
    if headers is not None:
        # объекты известны из потока заголовков: файлов <Класс>.json в дампе нет.
        # Обход всё равно ведёт дерево — от его порядка зависят id объектов
        # (sorted() по глубине устойчив, поэтому порядок dict objects сохраняется)
        objects = {}
        for dirpath, _files in tree:
            record = headers.get(rel_by_dir[dirpath])
            if record:
                objects[dirpath] = record[0]
    else:
        objects = _find_objects(tree, dump_dir)
    if dump_dir not in objects:
        raise ValueError(f'В {dump_dir} не найден корневой объект (Configuration.json и т.п.)')

    conn = sqlite3.connect(db_path)
    stats = {'objects': 0, 'modules': 0, 'methods': 0, 'files': 0, 'files_content': 0,
             'skd': 0, 'attributes': 0, 'refs': 0, 'enum_values': 0, 'predefined': 0,
             'subconto': 0,
             'common_targets': 0, 'tabular': 0, 'xdto_types': 0, 'xdto_properties': 0,
             'role_rights': 0, 'role_rls_templates': 0, 'role_rights_failed': 0}
    try:
        # база пересоздаётся с нуля при каждом запуске: отключаем fsync для скорости,
        # но журнал оставляем rollback (не MEMORY) — прерванная запись должна
        # откатываться к согласованному состоянию, а не оставлять «полупустой» файл
        conn.execute('PRAGMA synchronous=OFF')
        # увеличиваем кэш страниц с 2 МБ до 256 МБ — меньше чтений с диска при вставке
        conn.execute('PRAGMA cache_size=-262144')
        # страница 16 КБ до создания таблиц: меньше узлов B-дерева на тех же данных
        conn.execute('PRAGMA page_size=16384')
        conn.executescript(SCHEMA)
        # штамп ревизии схемы: сервер по нему отличает свою базу от устаревшей
        conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        conn.execute('BEGIN')
        cur = conn.execute(
            INSERT_SQL['source'],
            (source_file or '', datetime.now().isoformat(timespec='seconds'),
             source_size, source_sha256, __version__, skipped_objects)
        )
        source_id = cur.lastrowid

        # первый проход: сведения об объектах и порядок братьев (ord) —
        # общий с инкрементальным обновлением cf (cf_update)
        infos = build_infos(dump_dir, tree, rel_by_dir, objects, headers)

        # id объектов — по порядку вставки (таблица пересоздаётся с нуля)
        dir_to_id = {}
        obj_header_file = {}
        obj_params = []
        for rel in sorted(infos, key=lambda r: r.count('/')):
            info = infos[rel]
            dir_to_id[rel] = len(obj_params) + 1
            obj_header_file[info['dirpath']] = f'{info["stem"]}.json'
            obj_params.append((
                source_id, dir_to_id.get(info['parent_rel']),
                info['ord'], rel, info['stem'], TYPE_RU.get(info['stem'], info['stem']),
                info['name'], info['uuid'],
                info['header'].get('comment'), info['header'].get('obj_version'),
                info['header_text'] or json.dumps(info['header'], ensure_ascii=False)))
        conn.executemany(INSERT_SQL['meta_object'], obj_params)
        stats['objects'] += len(obj_params)
        for rel, info in infos.items():
            if info['parent_rel'] is None:
                conn.execute(
                    'UPDATE source SET root_type=?, root_name=?, root_uuid=? WHERE id=?',
                    (info['stem'], info['name'], info['uuid'], source_id)
                )

        rel_to_id = {rel: dir_to_id[rel] for rel in infos}
        uuid_to_id = {i['uuid']: rel_to_id[r] for r, i in infos.items() if i['uuid']}
        uuid_to_path = {i['uuid']: r for r, i in infos.items() if i['uuid']}
        # алиасы: ссылочные uuid новых платформ — ведущие uuid заголовка объекта
        # (см. _header_alias_uuids). setdefault — первичный uuid (.id.json) важнее;
        # коллизий между объектами нет, проверено на реальных конфигурациях
        for rel, info in infos.items():
            for alias in _header_alias_uuids(info['header']):
                uuid_to_path.setdefault(alias, rel)
                uuid_to_id.setdefault(alias, rel_to_id[rel])

        # реквизиты объектов (имя + тип) в порядке объявления
        name2paths = {}
        for rel, info in infos.items():
            name2paths.setdefault(info['name'], []).append(rel)
        root_stem = objects.get(dump_dir, 'Configuration')
        ref2name = _read_refmap(os.path.join(dump_dir, f'{root_stem}.10.json'))
        dt_map, dt_members = _defined_type_map(infos)
        resolver = _TypeResolver(uuid_to_path, name2paths, ref2name, dt_map, dt_members)
        attr_params = []
        ref_params = []
        for rel, info in infos.items():
            bags = []
            attrs = _extract_attributes(info['header'], resolver, bags)
            # табличные части — из того же обхода заголовка (отдельный
            # _section_bags обошёл бы дерево ещё раз)
            info['tabular'] = _tabular_rows(bags)
            for ord_no, (name, type_str, links, tabular, uuid) in enumerate(attrs):
                attr_params.append((dir_to_id[rel], ord_no, name, type_str,
                                    tabular, uuid))
                attr_id = len(attr_params)
                # связи реквизита с объектами метаданных по ссылочным uuid;
                # target_path хранит цель по пути даже когда объект не найден —
                # инкрементальное обновление переразрешает ссылку позже
                for l_ord, (l_uuid, l_path) in enumerate(links):
                    ref_params.append((attr_id, l_ord, l_uuid,
                                       dir_to_id.get(l_path) if l_path else None,
                                       l_path))
        conn.executemany(INSERT_SQL['meta_attribute'], attr_params)
        conn.executemany(INSERT_SQL['attribute_ref'], ref_params)
        stats['attributes'] += len(attr_params)
        stats['refs'] += len(ref_params)

        # значения перечислений, предопределённые, привязки общих реквизитов,
        # подобъекты (заглушка — таблица meta_subobject пока пустая)
        tab_params = []
        enum_params = []
        common_params = []
        predef_params = []
        subconto_params = []
        subobject_params = []
        form_attr_params = []
        form_cmd_params = []
        form_evt_params = []
        form_par_params = []
        objprop_params = []
        http_params = []
        wsop_params = []
        for rel, info in infos.items():
            obj_id = dir_to_id[rel]
            rows = collect_object_rows(info, obj_id, resolver, uuid_to_id,
                                       uuid_to_path)
            tab_params.extend(rows['meta_tabular'])
            subobject_params.extend(rows['meta_subobject'])
            enum_params.extend(rows['enum_value'])
            common_params.extend(rows['common_target'])
            predef_params.extend(rows['predefined'])
            form_attr_params.extend(rows['form_attribute'])
            form_cmd_params.extend(rows['form_command'])
            form_evt_params.extend(rows['form_event'])
            form_par_params.extend(rows['form_parameter'])
            objprop_params.extend(rows['object_property'])
            http_params.extend(rows['http_method'])
            wsop_params.extend(rows['webservice_operation'])
            subconto_params.extend(rows['subconto_raw'])
        conn.executemany(INSERT_SQL['meta_tabular'], tab_params)
        if subobject_params:
            conn.executemany(INSERT_SQL['meta_subobject'], subobject_params)
        conn.executemany(INSERT_SQL['enum_value'], enum_params)
        conn.executemany(INSERT_SQL['common_target'], common_params)
        conn.executemany(INSERT_SQL['predefined'], predef_params)
        conn.executemany(INSERT_SQL['form_attribute'], form_attr_params)
        conn.executemany(INSERT_SQL['form_command'], form_cmd_params)
        conn.executemany(INSERT_SQL['form_event'], form_evt_params)
        conn.executemany(INSERT_SQL['form_parameter'], form_par_params)
        conn.executemany(INSERT_SQL['object_property'], objprop_params)
        conn.executemany(INSERT_SQL['http_method'], http_params)
        conn.executemany(INSERT_SQL['webservice_operation'], wsop_params)
        stats['tabular'] += len(tab_params)
        stats['enum_values'] += len(enum_params)
        stats['common_targets'] += len(common_params)
        stats['predefined'] += len(predef_params)
        stats['form_attributes'] = len(form_attr_params)
        stats['form_commands'] = len(form_cmd_params)
        stats['form_events'] = len(form_evt_params)
        stats['form_parameters'] = len(form_par_params)
        stats['object_properties'] = len(objprop_params)
        stats['http_methods'] = len(http_params)
        stats['webservice_operations'] = len(wsop_params)
        if subconto_params:
            # id предопределённых известны только после вставки, а вид субконто — это
            # другой предопределённый элемент (ПВХ), поэтому ссылки разрешаются вторым проходом
            ids = {(o, n): i for i, o, n in conn.execute(
                'SELECT id, object_id, ord FROM predefined')}
            kinds = {u: i for i, u in conn.execute(
                'SELECT id, uuid FROM predefined WHERE uuid IS NOT NULL')}
            sub_rows = [(ids[(o, n)], s, u, kinds.get(u), f)
                        for o, n, s, u, f in subconto_params if (o, n) in ids]
            conn.executemany(INSERT_SQL['predefined_subconto'], sub_rows)
            stats['subconto'] += len(sub_rows)

        # состав подсистем: ссылки из заголовка подсистемы в порядке объявления
        sub_params = []
        for rel, info in infos.items():
            if info['stem'] != 'Subsystem':
                continue
            flat = []
            _flatten_uuids(info['header'], flat)
            parent_uuid = infos[info['parent_rel']]['uuid'] if info['parent_rel'] else None
            seen = set()
            ord_no = 0
            for value in flat:
                target = uuid_to_id.get(value)
                if target is None or value == info['uuid'] or value == parent_uuid:
                    continue
                if value in seen:
                    continue
                seen.add(value)
                sub_params.append((rel_to_id[rel], target, ord_no))
                ord_no += 1
        conn.executemany(INSERT_SQL['subsystem_content'], sub_params)

        module_re_tpl = {}

        def module_re(stem):
            res = module_re_tpl.get(stem)
            if res is None:
                res = re.compile(rf'^{re.escape(stem)}\.(?P<code>.+)\.(?P<ext>bsl|text|image|bin)$')
                module_re_tpl[stem] = res
            return res

        # предпроход: список модулей в порядке обхода — для параллельного разбора
        bsl_tasks = []  # (path, object_id, code_name, context)
        for dirpath, files in tree:
            rel = rel_by_dir[dirpath]
            object_id = dir_to_id.get(rel)
            if not object_id:
                continue
            stem = objects.get(dirpath)
            for fn, _size in files:
                m = module_re(stem).match(fn)
                if m and m.group('ext') == 'bsl':
                    context = None
                    if stem == 'CommonModule':
                        context = _common_module_context(infos[rel]['header'])
                    bsl_tasks.append((os.path.join(dirpath, fn), object_id,
                                      m.group('code'), context))

        # CPU-тяжёлый разбор модулей — в пуле процессов; данные остаются на диске
        # (в stream-сборке диска нет — тела модулей передаются воркерам через IPC)
        parsed = parse_bsl_modules([task[0] for task in bsl_tasks], workers)
        parsed_by_path = {t[0]: (res[0], res[1], t[2], t[3])
                          for t, res in zip(bsl_tasks, parsed)}

        module_params = []
        method_params = []
        file_params = []
        skd_params = []
        module_id_seq = 0

        def flush(buf, sql):
            if buf:
                conn.executemany(sql, buf)
                buf.clear()

        for dirpath, files in tree:
            rel = rel_by_dir[dirpath]
            object_id = dir_to_id.get(rel)
            stem = objects.get(dirpath)
            prefix = rel + '/' if rel else ''
            for fn, size in files:
                full = os.path.join(dirpath, fn)
                rel_file = prefix + fn
                if object_id and fn == obj_header_file.get(dirpath):
                    continue
                if object_id and fn == f'{stem}.id.json':
                    continue
                ext = fn.rsplit('.', 1)[-1].lower() if '.' in fn else ''
                if object_id:
                    m = module_re(stem).match(fn)
                    if m and m.group('ext') == 'bsl':
                        # pop — отдаём память по мере вставки
                        module_body, methods, code_name, context = parsed_by_path.pop(full)
                        module_id_seq += 1
                        module_params.append((object_id, code_name, context, module_body))
                        ord_no = 0
                        for method in methods:
                            method_params.append((
                                module_id_seq, ord_no, method['kind'], method['name'],
                                method['signature'], int(method['is_export']),
                                ', '.join(method['directives']), method['description'],
                                method['line_start'], method['line_end'],
                                method['body']))
                            ord_no += 1
                        stats['modules'] += 1
                        stats['methods'] += len(methods)
                        # файл модуля тоже отражаем в file (без data — тело в module):
                        # это полная карта «объект → файл дампа» для внешних инструментов
                        file_params.append((source_id, object_id, rel_file, 'bsl',
                                            size, None))
                        stats['files'] += 1
                        if len(method_params) >= 50000:
                            flush(module_params, INSERT_SQL['module'])
                            flush(method_params, INSERT_SQL['method'])
                        continue
                data = None
                if ext in TEXT_KINDS:
                    data = _read_text(full).encode('utf-8')
                    stats['files_content'] += 1
                elif store_blobs:
                    data = _vbytes(full)
                    stats['files_content'] += 1
                if object_id and ext == 'mxl':
                    mxl.insert_document(conn, object_id, data if data is not None else _vbytes(full), stats)
                if object_id and ext == 'bin':
                    raw = _vbytes(full)
                    skd = _extract_skd_queries_raw(raw)
                    if skd:
                        for ord_no, query in enumerate(skd):
                            skd_params.append((object_id, ord_no, query))
                        stats['skd'] += len(skd)
                    # полный XML схемы СКД (ревизия 18) — читается из базы без выгрузки
                    _insert_skd_schema(conn, object_id, raw, stats)
                    # содержимое пакета XDTO — тоже XML в .bin, но другой разметки
                    package = xdto.parse_package(full, raw=raw)
                    if package:
                        _insert_xdto(conn, object_id, package, stats)
                file_params.append((source_id, object_id, rel_file, ext or 'bin', size, data))
                stats['files'] += 1
                if len(file_params) >= 2000:
                    flush(file_params, INSERT_SQL['file'])
                    flush(skd_params, INSERT_SQL['skd_query'])
        flush(module_params, INSERT_SQL['module'])
        flush(method_params, INSERT_SQL['method'])
        flush(file_params, INSERT_SQL['file'])
        flush(skd_params, INSERT_SQL['skd_query'])
        # права ролей — после объектов: нужны их id и карта uuid -> объект
        _write_role_rights(conn, dump_dir, stats)
        # состояние гранул cf — основа инкрементального обновления (cf_update)
        granules = granule_fingerprints(dump_dir, tree, rel_by_dir)
        conn.executemany(INSERT_SQL['cf_granule'], sorted(granules.items()))
        conn.commit()
        # WAL: инкрементальное обновление (update_cf) работает при подключённом
        # read-only MCP-сервере — писатель и читатели не блокируют друг друга.
        # Переключить режим при живом сервере нельзя (нужен эксклюзивный доступ),
        # поэтому база становится WAL сразу при сборке, пока её никто не держит.
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    # FTS-индекс — после закрытия базы: он собирается в приставные файлы-шарды,
    # а рабочие процессы открывают базу read-only
    if build_fts:
        build_fts_index(db_path, workers=workers)
    return stats
