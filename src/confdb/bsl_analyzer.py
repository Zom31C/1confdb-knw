"""Статический анализ кода 1С (BSL) по тексту и базе знаний конфигурации.

Основа инструментов method_dependencies и method_result_schema MCP-сервера:
понять, что использует фрагмент кода, не запуская платформу.

Анализ лексический, а не полноценный парсер BSL: текст разбирается на строковые
литералы и комментарии, точечные вызовы, обращения к менеджерам метаданных и
тексты запросов (которые проверяются уже настоящим парсером query_lang). Всё,
что достоверно проверить нельзя, попадает в список «не разрешено», а не
выдаётся за ошибку.

Синтаксис текста модулей здесь НЕ проверяется: для этого есть отдельный парсер
`bsl_syntax.py` (инструмент MCP `check_syntax`). Этот модуль — только
лексический анализ для зависимостей и схем результатов.
"""
import bisect
import re

from .query_lang import QueryError, check_query_full, parse_query

# Менеджеры метаданных в BSL пишутся во множественном числе:
# 'Справочники.Номенклатура'. Значение — англ. stem типа объекта (TYPE_RU).
BSL_MANAGERS = {
    'справочники': 'Catalog',
    'документы': 'Document',
    'перечисления': 'Enum',
    'регистрысведений': 'InformationRegister',
    'регистрынакопления': 'AccumulationRegister',
    'регистрыбухгалтерии': 'AccountingRegister',
    'регистрырасчета': 'CalculationRegister',
    'планысчетов': 'ChartOfAccounts',
    # тип в meta_object — 'ChartOfCharacteristicType' (единственное число,
    # как и префикс ПланВидовХарактеристик в query_lang.QUERY_PREFIXES);
    # множественное 'ChartOfCharacteristicTypes' не разрешалось никогда
    'планывидовхарактеристик': 'ChartOfCharacteristicType',
    'планывидоврасчета': 'ChartOfCalculationTypes',
    'планыобмена': 'ExchangePlan',
    'обработки': 'DataProcessor',
    'отчеты': 'Report',
    'бизнеспроцессы': 'BusinessProcess',
    'задачи': 'Task',
    'константы': 'Constant',
    'критерииотбора': 'FilterCriterion',
    'хранилищанастроек': 'SettingsStorage',
    'журналыдокументов': 'DocumentJournal',
    'внешниеисточникиданных': 'ExternalDataSource',
}

ID = r'[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё_0-9]*'

# Точечный вызов: 'Модуль.Метод('. Смотрим назад, чтобы не принимать хвост
# цепочки 'Таблица.Колонки.Добавить(' за обращение к общему модулю 'Колонки'.
RE_DOTTED_CALL = re.compile(rf'(?<![\w.])({ID})\s*\.\s*({ID})\s*\(')
# Обращение к менеджеру метаданных: 'Справочники.Номенклатура'
RE_MANAGER = re.compile(
    rf'(?P<prefix>\.\s*)?\b(?P<manager>{"|".join(BSL_MANAGERS)})\s*\.\s*'
    rf'(?P<member>{ID})(?P<call>\s*\()?', re.IGNORECASE)
# Одиночный вызов (локальный метод модуля или глобальный метод платформы)
RE_PLAIN_CALL = re.compile(rf'(?<![\w.])(?<!\.)\b({ID})\s*\(')
# Объявление метода: его имя — не вызов
RE_DECL = re.compile(rf'\b(?:Процедура|Функция)\s+({ID})\s*\(', re.IGNORECASE)
# Параметры объявленных в тексте методов
RE_DECL_PARAMS = re.compile(
    rf'\b(?:Процедура|Функция)\s+{ID}\s*\(([^()]*)\)', re.IGNORECASE)
# ключевое слово 'Знач' перед именем параметра (обязательно с разделителем,
# иначе пострадают имена вроде 'Значение')
RE_PARAM_ZNACH = re.compile(r'^знач\s+', re.IGNORECASE)

# Объекты глобального контекста платформы: общие модули с такими именами
# не встречаются, а обращение к ним — не ошибка
PLATFORM_GLOBALS = frozenset({
    'метаданные', 'параметрысеанса', 'библиотекакартинок', 'webцвета',
    'символы', 'библиотекастилей', 'webшрифты', 'глобальныепеременные',
})
RE_ASSIGN = re.compile(rf'(?:^|[;\s(,])({ID})\s*=(?!=)')
RE_FOR_EACH = re.compile(rf'\bДля\s+Каждого\s+({ID})', re.IGNORECASE)
RE_FOR_TO = re.compile(rf'\bДля\s+({ID})\s*=', re.IGNORECASE)
RE_VAR = re.compile(rf'^\s*Перем\s+({ID}(?:\s*,\s*{ID})*)', re.IGNORECASE | re.MULTILINE)
RE_QUERY_HEAD = re.compile(r'^\s*(?:ВЫБРАТЬ|ВЫРАЗИТЬ|SELECT)\b', re.IGNORECASE)
RE_HAS_SOURCE = re.compile(r'\b(?:ИЗ|FROM)\b', re.IGNORECASE)
# '+' сразу за литералом — запрос собран конкатенацией с переменной, текст неполный
RE_CONCAT_TAIL = re.compile(r'\s*\+')
RE_COLUMN_ADD = re.compile(rf'\.\s*Колонки\s*\.\s*Добавить\s*\(\s*"([^"]+)"',
                           re.IGNORECASE)
RE_COLUMN_ADD_VAR = re.compile(r'\.\s*Колонки\s*\.\s*Добавить\s*\(\s*([^,)\s"]+)',
                               re.IGNORECASE)
RE_STRUCTURE = re.compile(r'Нов(?:ый|ая)\s+Структура\s*\(\s*"([^"]+)"',
                          re.IGNORECASE)
RE_NEW_TABLE = re.compile(r'Нов(?:ый|ая)\s+(?:Фиксированная)?ТаблицаЗначений',
                          re.IGNORECASE)
RE_QUERY_RESULT = re.compile(r'Выполнить\s*\(\s*\)\s*\.\s*Выгрузить', re.IGNORECASE)
# Динамические вызовы: Вычислить("ИмяМетода") или Выполнить("Код")
# Ищем имя функции и позицию, чтобы потом найти строковый литерал-аргумент
RE_DYNAMIC_CALL = re.compile(
    r'(?<![\w.])(Вычислить|Выполнить)\s*\(', re.IGNORECASE)
# Строковый литерал, похожий на идентификатор: буквы/цифры/подчёркивания/точки
# Например: "МойМетод", "ОбщийМодуль.Функция", "Справочники.Номенклатура"
RE_IDENTIFIER_LITERAL = re.compile(
    r'^[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё_0-9]*(?:\.[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё_0-9]*)*$')

# Слова языка, которые регулярное выражение вызова принимает за имя метода.
# Синтаксис текста модулей здесь НЕ проверяется: для этого есть отдельный
# парсер bsl_syntax.py (инструмент check_syntax), дублировать его не нужно.
LANGUAGE_WORDS = frozenset({
    'процедура', 'функция', 'конецпроцедуры', 'конецфункции', 'если', 'тогда',
    'иначе', 'иначеесли', 'конецесли', 'для', 'пока', 'цикл', 'конеццикла',
    'каждого', 'из', 'по', 'попытка', 'исключение', 'конецпопытки', 'возврат',
    'перем', 'экспорт', 'знач', 'и', 'или', 'не', 'выполнить', 'новый', 'новая',
})

# контекст вызывающего кода: директивы метода -> что разрешено
CLIENT_DIRECTIVES = ('&наклиенте', '&наклиентенасервере',
                     '&наклиентенасерверебезконтекста')
SERVER_DIRECTIVES = ('&насервере', '&наклиентенасервере',
                     '&наклиентенасерверебезконтекста')


def _blank(text):
    """Замена содержимого на пробелы с сохранением переводов строк и длины."""
    return ''.join(c if c == '\n' else ' ' for c in text)


def scan(text, *, comments=None):
    """(текст без литералов и комментариев, список литералов).

    Литерал — (start, end, значение): строка в кавычках с '' как экранировкой
    и с поддержкой многострочных строк 1С, где продолжение начинается с '|'.
    Маска сохраняет длину и переводы строк, поэтому номера строк по ней
    совпадают с исходными. При переданном списке comments сохраняются
    тексты комментариев в порядке появления.
    """
    masked = []
    literals = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    j += 1
                    break
                if c == '\n':
                    # многострочный литерал: следующая непустая позиция — '|'
                    k = j + 1
                    while k < n and text[k] in ' \t\r':
                        k += 1
                    if k < n and text[k] == '|':
                        buf.append('\n')
                        j = k + 1
                        continue
                    break  # незакрытая строка — оставляем как есть
                buf.append(c)
                j += 1
            literals.append((i, j, ''.join(buf)))
            masked.append(_blank(text[i:j]))
            i = j
        elif ch == '/' and i + 1 < n and text[i + 1] == '/':
            j = text.find('\n', i)
            j = n if j < 0 else j
            if comments is not None:
                comments.append(text[i:j].strip())
            masked.append(' ' * (j - i))
            i = j
        else:
            masked.append(ch)
            i += 1
    return ''.join(masked), literals


class LineIndex:
    """Номер строки (от 1) по позиции в тексте."""

    def __init__(self, text):
        self.starts = [0]
        for i, ch in enumerate(text):
            if ch == '\n':
                self.starts.append(i + 1)

    def __call__(self, pos):
        return bisect.bisect_right(self.starts, pos)


def local_names(masked, params=()):
    """Имена локальных переменных и параметров — чтобы не принимать их за модули."""
    names = {str(p).strip().lower() for p in params if str(p).strip()}
    names |= {m.group(1).lower() for m in RE_ASSIGN.finditer(masked)}
    names |= {m.group(1).lower() for m in RE_FOR_EACH.finditer(masked)}
    names |= {m.group(1).lower() for m in RE_FOR_TO.finditer(masked)}
    for m in RE_VAR.finditer(masked):
        names |= {part.strip().lower() for part in m.group(1).split(',')}
    # параметры методов, объявленных в этом же тексте: проверка произвольного
    # кода или целого модуля приходит без сигнатуры
    for m in RE_DECL_PARAMS.finditer(masked):
        names |= {name.lower() for name in split_params(m.group(1))}
    names.discard('')
    return names


# условия строки: препроцессор (#Если/#ИначеЕсли/#Иначе/#КонецЕсли) и блоки
# (Если…Тогда/Цикл/Попытка). Считаются по маскированному тексту — литералы
# и комментарии ключевыми словами не считаются.
RE_PREPROC = re.compile(
    r'^\s*#\s*(Если|If|ИначеЕсли|ElsIf|ElseIf|Иначе|Else|КонецЕсли|EndIf)\b'
    r'\s*(.*)', re.IGNORECASE)
RE_OPEN_THEN = re.compile(r'\b(?:Тогда|Then)\b', re.IGNORECASE)
RE_OPEN_CYCLE = re.compile(r'\b(?:Цикл|Do)\b', re.IGNORECASE)
RE_OPEN_TRY = re.compile(r'\b(?:Попытка|Try)\b', re.IGNORECASE)
RE_CLOSE_IF = re.compile(r'\b(?:КонецЕсли|EndIf)\b', re.IGNORECASE)
RE_CLOSE_CYCLE = re.compile(r'\b(?:КонецЦикла|EndDo)\b', re.IGNORECASE)
RE_CLOSE_TRY = re.compile(r'\b(?:КонецПопытки|EndTry)\b', re.IGNORECASE)


def _pop_block(blocks, prefix):
    for i in range(len(blocks) - 1, -1, -1):
        if blocks[i].startswith(prefix):
            del blocks[i]
            return


def _conditions_by_line(masked):
    """Для каждой строки (1..N): состояние условий ПЕРЕД ней.

    Статическое приближение: препроцессор отслеживается точно (стек
    #Если/#ИначеЕсли/#Иначе/#КонецЕсли), рантайм-блоки — по открывающим и
    закрывающим ключевым словам в строке, поэтому однострочное
    «Если … Тогда …; КонецЕсли;» условием не считается.
    """
    preproc, blocks = [], []
    states = []
    for idx, line in enumerate(masked.split('\n'), 1):
        states.append((list(preproc), list(blocks)))
        m = RE_PREPROC.match(line)
        if m:
            kw = m.group(1).lower()
            tail = m.group(2).strip()
            if kw in ('если', 'if'):
                preproc.append(f'#Если {tail} (строка {idx})')
            elif kw in ('иначеесли', 'elsif', 'elseif'):
                if preproc:
                    preproc.pop()
                preproc.append(f'#ИначеЕсли {tail} (строка {idx})')
            elif kw in ('иначе', 'else'):
                if preproc:
                    preproc.pop()
                preproc.append(f'#Иначе (строка {idx})')
            elif preproc:
                preproc.pop()
            continue
        for _ in range(len(RE_OPEN_THEN.findall(line))):
            blocks.append(f'блок Если (строка {idx})')
        for _ in range(len(RE_OPEN_CYCLE.findall(line))):
            blocks.append(f'блок Цикл (строка {idx})')
        for _ in range(len(RE_OPEN_TRY.findall(line))):
            blocks.append(f'блок Попытка (строка {idx})')
        for _ in range(len(RE_CLOSE_IF.findall(line))):
            _pop_block(blocks, 'блок Если')
        for _ in range(len(RE_CLOSE_CYCLE.findall(line))):
            _pop_block(blocks, 'блок Цикл')
        for _ in range(len(RE_CLOSE_TRY.findall(line))):
            _pop_block(blocks, 'блок Попытка')
    states.append((list(preproc), list(blocks)))
    return states


def conditions_at(text, line):
    """Условия, окружающие строку line (от 1) текста: препроцессор + блоки."""
    masked, _ = scan(text or '')
    states = _conditions_by_line(masked)
    if 1 <= line <= len(states):
        preproc, blocks = states[line - 1]
        return preproc + blocks
    return []


def call_sites(text, name):
    """Места вызова метода name: [(строка, форма, левая часть, условия)].

    Форма: 'dotted' — Left.Name( (левая часть возвращена: общий модуль,
    объект или переменная — различает вызывающий), 'plain' — голый вызов
    (метод того же модуля или глобальный контекст), 'string' — диспетчеризация
    строкой (Вычислить/Выполнить с литералом name). Объявление метода
    (Процедура/Функция name) вызовом не считается; комментарии и литералы
    невидимы (маскированный scan). Условия — статическое приближение
    conditions_at для строки вызова.
    """
    text = text or ''
    masked, literals = scan(text)
    lines = LineIndex(text)
    states = _conditions_by_line(masked)

    def conds(pos):
        line = lines(pos)
        if 1 <= line <= len(states):
            preproc, blocks = states[line - 1]
            return preproc + blocks
        return []

    out = []
    esc = re.escape(name)
    decl = re.compile(r'(?:Процедура|Функция)\s+$', re.IGNORECASE)
    for m in re.finditer(rf'({ID})\s*\.\s*({esc})\s*\(', masked,
                         re.IGNORECASE):
        out.append((lines(m.start(2)), 'dotted', m.group(1),
                    conds(m.start(2))))
    for m in re.finditer(rf'(?<![\w.])({esc})\s*\(', masked, re.IGNORECASE):
        if decl.search(masked[:m.start(1)]):
            continue  # объявление метода, а не вызов
        out.append((lines(m.start(1)), 'plain', None, conds(m.start(1))))
    for m in RE_DYNAMIC_CALL.finditer(masked):
        for start, _end, value in literals:
            if start < m.end():
                continue
            if masked[m.end():start].strip():
                break  # первый аргумент — не литерал
            low = value.strip().lower()
            if low == name.lower() or low.endswith('.' + name.lower()):
                out.append((lines(m.start()), 'string', m.group(1),
                            conds(m.start())))
            break
    out.sort(key=lambda item: item[0])
    return out


def split_params(signature):
    """Имена параметров метода из сигнатуры ('Знач А, Б = Неопределено')."""
    params = []
    depth = 0
    in_str = False
    current = []
    for ch in signature or '':
        if ch == '"':
            in_str = not in_str
        if not in_str:
            if ch in '([':
                depth += 1
            elif ch in ')]':
                depth -= 1
            elif ch == ',' and depth == 0:
                params.append(''.join(current))
                current = []
                continue
        current.append(ch)
    if current:
        params.append(''.join(current))
    names = []
    for raw in params:
        text = raw.split('=')[0].strip()
        # 'Знач' — ключевое слово перед именем параметра, а не начало имени:
        # срезать префикс у 'Значение' значило бы потерять параметр
        text = RE_PARAM_ZNACH.sub('', text).strip()
        if text:
            names.append(text)
    return names


def extract_queries(text):
    """Тексты запросов из строковых литералов: [(строка, текст, полный)].

    Соседние литералы, разделённые только пробелами и '+', склеиваются: запрос
    часто собирают по частям. «Полный» — есть секция ИЗ/FROM и текст не обрывается
    на конкатенации с переменной: неполный запрос проверять парсером бессмысленно,
    его ошибки синтаксиса были бы ложными.
    """
    masked, literals = scan(text)
    lines = LineIndex(text)
    groups = []
    current = None
    prev_end = None
    for start, end, value in literals:
        # промежуток между литералами смотрим по маске: комментарий между частями
        # запроса не должен разрывать группу
        gap = masked[prev_end:start] if prev_end is not None else ''
        if current is not None and re.fullmatch(r'[\s+]*', gap):
            current[2].append(value)
        else:
            current = [start, end, [value]]
            groups.append(current)
        current[1] = end
        prev_end = end
    out = []
    for start, end, values in groups:
        query = '\n'.join(values)
        if not RE_QUERY_HEAD.match(query):
            continue
        # '+' сразу за литералом — продолжение переменной или параметром, а не
        # другим литералом (тот попал бы в эту же группу): текст неполный
        truncated = RE_CONCAT_TAIL.match(masked, end) is not None
        out.append((lines(start), query,
                    bool(RE_HAS_SOURCE.search(query)) and not truncated))
    return out


def query_refs(query_text):
    """(таблицы, поля) из текста запроса; пустые списки, если разобрать не вышло."""
    try:
        ast = parse_query(query_text)
    except (QueryError, ValueError, IndexError, KeyError, TypeError):
        return [], []
    tables, fields = [], []
    _walk(ast, tables, fields)
    return tables, fields


def _walk(node, tables, fields):
    if isinstance(node, tuple) and node:
        if node[0] == 'table' and isinstance(node[1], list):
            tables.append('.'.join(str(s) for s in node[1]))
        elif node[0] == 'field' and isinstance(node[1], list):
            fields.append('.'.join(str(s) for s in node[1]))
    if isinstance(node, (list, tuple)):
        for child in node:
            _walk(child, tables, fields)
    elif isinstance(node, dict):
        for child in node.values():
            _walk(child, tables, fields)


def query_result_columns(query_text):
    """Имена колонок результата запроса: алиасы КАК либо последний сегмент поля."""
    try:
        ast = parse_query(query_text)
    except (QueryError, ValueError, IndexError, KeyError, TypeError):
        return []
    columns = []
    for node in _selects(ast):
        for item in node.get('items') or []:
            if not isinstance(item, tuple) or not item:
                continue
            if item[0] == 'star':
                columns.append('*')
            elif item[0] == 'expr' and len(item) >= 3:
                alias = item[2]
                if isinstance(alias, str) and alias:
                    columns.append(alias)
                else:
                    expr = item[1]
                    if isinstance(expr, tuple) and expr and expr[0] == 'field' \
                            and isinstance(expr[1], list) and expr[1]:
                        columns.append(str(expr[1][-1]))
                    else:
                        columns.append('<выражение>')
    return columns


def _selects(node, out=None):
    if out is None:
        out = []
    if isinstance(node, dict):
        if node.get('select'):
            out.append(node)
        for child in node.values():
            _selects(child, out)
    elif isinstance(node, (list, tuple)):
        for child in node:
            _selects(child, out)
    return out


def result_schema(text):
    """Эвристика схемы временной таблицы/результата: [(раздел, имя, строка)].

    Источники имён колонок: Колонки.Добавить("Имя"), Новая Структура("А, Б"),
    алиасы и поля запросов (КАК / последний сегмент). Имена, заданные
    переменной, помечаются как динамические — их состав из кода не достать.
    """
    masked, _ = scan(text)
    lines = LineIndex(text)
    found = []
    seen = set()

    def add(kind, name, line):
        key = (kind, name.lower())
        if key not in seen:
            seen.add(key)
            found.append((kind, name, line))

    for m in RE_COLUMN_ADD.finditer(text):
        add('колонка', m.group(1), lines(m.start()))
    # имя колонки переменной — по маске: строковые литералы уже учтены выше
    for m in RE_COLUMN_ADD_VAR.finditer(masked):
        add('колонка (имя из переменной)', m.group(1), lines(m.start()))
    for m in RE_STRUCTURE.finditer(text):
        for key in m.group(1).split(','):
            key = key.strip()
            if key:
                add('ключ структуры', key, lines(m.start()))
    for line, query, complete in extract_queries(text):
        for name in (query_result_columns(query) if complete else []):
            add('колонка запроса', name, line)
    tables = [m.start() for m in RE_NEW_TABLE.finditer(masked)]
    notes = []
    if tables:
        notes.append(f'создано таблиц значений: {len(tables)} '
                     f'(строки {", ".join(str(lines(p)) for p in tables[:8])})')
    if RE_QUERY_RESULT.search(masked):
        notes.append('результат запроса выгружается в таблицу значений '
                     '(Выполнить().Выгрузить()) — состав колонок даёт запрос')
    return found, notes


class BslContext:
    """Справочник общих модулей, их методов и объектов метаданных по базе."""

    def __init__(self, conn):
        from .query_lang import MetaContext
        self.conn = conn   # для фолбэков (поиск Асинх-объявлений в module.body)
        self.meta = MetaContext(conn)
        self.common = {}
        for name, path, context in conn.execute(
                'SELECT o.name, o.path, m.context FROM module m '
                'JOIN meta_object o ON o.id=m.object_id '
                "WHERE o.type='CommonModule'"):
            self.common[name.lower()] = {'name': name, 'path': path,
                                         'context': context or ''}
        self.common_methods = {}
        self.unknown_signatures = set()
        for module, name, is_export, kind, signature in conn.execute(
                'SELECT o.name, t.name, t.is_export, t.kind, t.signature '
                'FROM method t JOIN module m ON m.id=t.module_id '
                'JOIN meta_object o ON o.id=m.object_id '
                "WHERE o.type='CommonModule'"):
            key = (module.lower(), name.lower())
            if key in self.common_methods or signature is None:
                self.unknown_signatures.add(key)
            self.common_methods[key] = (
                int(is_export or 0), kind, signature or '')
        self.objects = {}
        for name, typ, path in conn.execute(
                'SELECT name, type, path FROM meta_object '
                "WHERE parent_id IS NOT NULL AND path NOT LIKE '%/%/%'"):
            self.objects.setdefault((typ, name.lower()), path)

    def resolve_manager(self, manager, name):
        """Путь объекта метаданных по обращению 'Справочники.Номенклатура'."""
        stem = BSL_MANAGERS.get(manager.lower())
        if stem is None:
            return None
        return self.objects.get((stem, name.lower()))

    def common_module(self, name):
        return self.common.get(name.lower())

    def common_method(self, module, name):
        return self.common_methods.get((module.lower(), name.lower()))


def analyze(text, ctx=None, params=(), caller_context=None, self_name=None,
            *, all_sites=False):
    """Разбор кода: общие модули, метаданные, запросы, неразрешённые обращения.

    Синтаксис текста модуля здесь не проверяется — этим занимается отдельный
    парсер `bsl_syntax.py` (инструмент MCP `check_syntax`).

    :param ctx: BslContext (None — проверки по базе пропускаются)
    :param params: имена параметров метода (считаются локальными)
    :param caller_context: 'client' | 'server' | None — контекст вызывающего кода
    :param self_name: имя разбираемого метода (его объявление — не вызов)
    :param all_sites: сохранять повторные места вызова общих модулей и обращения
        к метаданным
    """
    masked, literals = scan(text)
    lines = LineIndex(text)
    known = local_names(masked, params)
    if self_name:
        known.add(str(self_name).lower())
    known |= {m.group(1).lower() for m in RE_DECL.finditer(masked)}
    report = {
        'modules': [],        # (модуль, метод, строка, состояние)
        'metadata': [],       # (менеджер, имя, строка, путь или None)
        'manager_calls': [],  # (менеджер коллекции, метод, строка)
        'queries': [],        # (строка, текст, полный, ошибки, непроверенные)
        'tables': [],         # таблицы запросов
        'fields': [],         # поля запросов
        'unknown': [],        # (левая часть, метод, строка)
        'plain_calls': [],    # одиночные вызовы (локальные/глобальные)
        'context_warnings': [],
        'dynamic_calls': [],  # (строка, функция, литерал, разрешение)
    }

    # цепочка 'Справочники.Объект.Метод(' — вызов метода менеджера, а не
    # обращение к общему модулю: позицию имени объекта не считаем модулем
    manager_names = {m.start('member') for m in RE_MANAGER.finditer(masked)}

    seen_calls = set()
    for m in RE_DOTTED_CALL.finditer(masked):
        left, right = m.group(1), m.group(2)
        if (left.lower() in known or left.lower() in BSL_MANAGERS
                or m.start(1) in manager_names):
            continue
        line = lines(m.start())
        key = (left.lower(), right.lower())
        if not all_sites and key in seen_calls:
            continue
        seen_calls.add(key)
        if ctx is None:
            report['modules'].append((left, right, line, 'не проверено'))
            continue
        module = ctx.common_module(left)
        if module is not None:
            state = _check_common_method(ctx, module, right, caller_context,
                                         report)
            report['modules'].append((module['name'], right, line, state))
        elif left.lower() not in PLATFORM_GLOBALS:
            report['unknown'].append((left, right, line))

    seen_meta = set()
    for m in RE_MANAGER.finditer(masked):
        manager, name = m.group('manager', 'member')
        # 'Обработки', 'Отчеты', 'Константы', 'Задачи' — обычные имена переменных:
        # локальное имя не обращение к менеджеру метаданных (как и в цикле выше)
        if m.group('prefix') or manager.lower() in known:
            continue
        is_call = m.group('call') is not None
        key = (manager.lower(), name.lower(), is_call)
        if not all_sites and key in seen_meta:
            continue
        seen_meta.add(key)
        if is_call:
            report['manager_calls'].append((manager, name, lines(m.start())))
            continue
        path = ctx.resolve_manager(manager, name) if ctx else None
        report['metadata'].append((manager, name, lines(m.start()), path))

    for m in RE_PLAIN_CALL.finditer(masked):
        name = m.group(1)
        low = name.lower()
        if low in known or low in LANGUAGE_WORDS:
            continue
        if name not in report['plain_calls']:
            report['plain_calls'].append(name)

    for line, query, complete in extract_queries(text):
        errors, unverified = [], []
        if ctx is not None and complete:
            errors, unverified = check_query_full(query, ctx.meta)
        report['queries'].append((line, query, complete, errors, unverified))
        if complete:
            tables, fields = query_refs(query)
            report['tables'].extend(t for t in tables if t not in report['tables'])
            report['fields'].extend(f for f in fields if f not in report['fields'])

    # Динамические вызовы: Вычислить("Имя") и Выполнить("Код")
    # Ищем вызовы в masked и сопоставляем с литералами по позиции
    seen_dynamic = set()
    for m in RE_DYNAMIC_CALL.finditer(masked):
        func_name = m.group(1)
        after_paren = m.end()
        # Ищем литерал, начинающийся сразу после '(' (с возможным пробелом)
        for lit_start, lit_end, lit_value in literals:
            # Пропускаем пробелы между '(' и началом литерала
            gap = masked[after_paren:lit_start]
            if gap.strip():
                continue  # между '(' и литералом есть не-пробелы
            if lit_start < after_paren:
                continue  # литерал начинается до скобки
            # Нашли ближайший литерал после '('
            if not RE_IDENTIFIER_LITERAL.match(lit_value):
                break  # литерал не похож на идентификатор — пропускаем
            key = (func_name.lower(), lit_value)
            if key in seen_dynamic:
                break
            seen_dynamic.add(key)
            line = lines(m.start())
            resolution = _resolve_dynamic_literal(ctx, lit_value)
            report['dynamic_calls'].append(
                (line, func_name, lit_value, resolution))
            break

    return report


def _resolve_dynamic_literal(ctx, literal):
    """Попытка разрешить строковый литерал как имя метода/модуля/объекта.

    Возвращает человекочитаемую строку с результатом разрешения или
    'не разрешено', если ничего подходящего не найдено.
    """
    if ctx is None:
        return 'не проверено (контекст базы недоступен)'
    parts = literal.split('.')
    if len(parts) == 2:
        left, right = parts
        # 'Справочники.Номенклатура' — обращение к объекту через менеджер
        if left.lower() in BSL_MANAGERS:
            path = ctx.resolve_manager(left, right)
            if path:
                return f'объект метаданных: {path}'
            return 'объект не найден в базе'
        # 'ОбщийМодуль.Метод' — вызов метода общего модуля
        module = ctx.common_module(left)
        if module is not None:
            method = ctx.common_method(module['name'], right)
            if method is None:
                return f'метод не найден в модуле {module["path"]}'
            if not method[0]:
                return f'метод {module["path"]} не Экспорт'
            return f'метод общего модуля: {module["path"]}.{right} — ok'
        return 'не разрешено'
    if len(parts) == 1:
        name = parts[0]
        # Имя общего модуля
        module = ctx.common_module(name)
        if module is not None:
            return f'общий модуль: {module["path"]}'
        return 'не разрешено'
    return 'не разрешено'


def _check_common_method(ctx, module, method_name, caller_context, report):
    """Состояние вызова метода общего модуля + предупреждения о контексте."""
    found = ctx.common_method(module['name'], method_name)
    if found is None:
        state = f'метод не найден в модуле {module["path"]}'
    elif not found[0]:
        state = f'метод {module["path"]} не Экспорт — вызов извне не работает'
    else:
        state = 'ok'
    conflict = context_conflict(caller_context, module['context'])
    if conflict:
        report['context_warnings'].append(
            f'{module["name"]}.{method_name}: {conflict} '
            f'(контекст модуля: {module["context"] or "не задан"})')
    return state


def context_conflict(caller_context, callee_context):
    """'вызов серверного модуля из клиентского контекста' либо None."""
    if caller_context != 'client' or not callee_context:
        return None
    low = callee_context.lower()
    if 'клиент' in low:
        return None
    # модуль с признаком «Серверный вызов» (Вызов сервера) легально вызывается
    # с клиента через серверный прокси — конфликтом не считается
    if 'вызов сервера' in low:
        return None
    if 'сервер' in low:
        return ('серверный общий модуль вызывается из клиентского контекста — '
                'нужен вызов через серверный метод')
    return None


def caller_context(directives, module_context=None):
    """'client' | 'server' | None по директивам метода и контексту модуля."""
    low = (directives or '').lower()
    client = any(d in low for d in CLIENT_DIRECTIVES)
    server = any(d in low for d in SERVER_DIRECTIVES)
    if client and not server:
        return 'client'
    if server and not client:
        return 'server'
    ctx = (module_context or '').lower()
    if 'клиент' in ctx and 'сервер' not in ctx:
        return 'client'
    if 'сервер' in ctx and 'клиент' not in ctx:
        return 'server'
    return None
