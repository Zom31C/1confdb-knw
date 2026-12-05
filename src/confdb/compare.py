"""Сравнение объектов и конфигураций между двумя базами знаний.

Задача — ответить на вопросы «чем доработанная конфигурация отличается от
типовой» и «что именно делает расширение» без ручного сопоставления двух
паспортов объекта. Обе базы открыты read-only; объект сравнивается по снимку
(snapshot): тип, реквизиты с типами, табличные части, группы полей регистра,
модули, методы, вложенные объекты, запросы СКД и состав пакета XDTO.

Тела модулей и методов в снимке хранятся как sha1 — сравнение не тянет
мегабайты кода в память второй раз, а разница «изменилось/не изменилось»
для кода важнее, чем его текст (текст отдаёт get_method).
"""
import difflib
import hashlib
import re
import sqlite3
from collections import Counter, defaultdict, namedtuple
from contextlib import ExitStack, contextmanager

from .bsl_analyzer import BSL_MANAGERS, analyze, scan, split_params
from .bsl_parser import RE_ASYNC
from .header_props import REGISTER_KINDS, register_field_kinds

# сколько позиций показывать в одной секции отчёта
MAX_ITEMS = 40

# структурированное различие для пагинации и идентификации
DiffItem = namedtuple('DiffItem', ['id', 'section', 'kind', 'description'])

REGISTER_TYPES = frozenset({
    'InformationRegister', 'AccumulationRegister',
    'AccountingRegister', 'CalculationRegister',
})

# 'Ссылка: Catalog/Х' — цель внутри этой же базы; 'Ссылка: Х' — имя без пути
# (так выглядит ссылка на объект основной конфигурации из расширения)
RE_REF = re.compile(r'Ссылка:\s*([^|()]+)')

# директивы перехвата расширения: &Вместо("Х"), &После("Х"), &Перед("Х"),
# &ИзменениеИКонтроль("Х"); контекстные директивы (&НаСервере…) перехватами
# не являются
RE_INTERCEPT = re.compile(
    r'&\s*(Вместо|После|Перед|ИзменениеИКонтроль)\s*\(\s*"([^"]+)"',
    re.IGNORECASE)

INTERCEPT_VERBS = {
    'вместо': 'замещает целевой метод',
    'после': 'вставляет код после целевого метода',
    'перед': 'вставляет код перед целевым методом',
    'изменениеиконтроль': 'изменяет целевой метод (вариант с контролем)',
}

SECTION_NAMES = {
    'type': 'тип', 'name': 'имя', 'comment': 'комментарий', 'attrs': 'реквизиты и поля',
    'tabular': 'табличные части', 'children': 'подобъекты', 'modules': 'модули',
    'methods': 'методы', 'skd': 'СКД', 'xdto': 'XDTO',
    'form_attribute': 'реквизиты форм', 'form_command': 'команды форм',
    'form_event': 'события форм', 'form_parameter': 'параметры форм',
}

FORM_SECTIONS = {
    'form_attribute': ('name', ('type_str', 'main_attr', 'saved_data'),
                       ('тип', 'основной реквизит', 'сохранение')),
    'form_command': ('name', ('action', 'modifies_data'),
                     ('обработчик', 'изменение данных')),
    'form_event': ('event', ('handler',), ('обработчик',)),
    'form_parameter': ('name', ('type_str', 'key_param'), ('тип', 'ключевой')),
}


def sha1(text):
    return hashlib.sha1((text or '').encode('utf-8')).hexdigest()


@contextmanager
def read_snapshots(*connections):
    """Многозапросный отчёт читает один снимок каждой базы, включая режим WAL."""
    with ExitStack() as stack:
        for conn in dict.fromkeys(connections):
            if not conn.in_transaction:
                conn.execute('BEGIN')
                stack.enter_context(conn)
            # BEGIN отложенный. Закрепляем снимок сразу чтением таблицы.
            conn.execute('SELECT id FROM source LIMIT 1').fetchone()
        yield


def _xdto_snapshot(conn, oid):
    """{имя типа: (базовый тип, отпечаток свойств)} — состав пакета XDTO.

    Сравниваются только именованные типы: свойства вложенного анонимного типа
    входят в отпечаток свойства-владельца, поэтому его изменение видно как
    изменение именованного типа, а не как пропавший тип без имени.
    """
    try:
        types = {tid: (name, base, facets, values) for tid, name, base,
                 facets, values in conn.execute(
                     'SELECT id, name, base, facets, enum_values'
                     ' FROM xdto_type WHERE object_id=?', (oid,))}
        rows = conn.execute(
            'SELECT type_id, ord, name, type, lower_bound, upper_bound,'
            ' nillable, form, nested_type_id, extra FROM xdto_property'
            ' WHERE object_id=? ORDER BY type_id, ord', (oid,)).fetchall()
    except sqlite3.OperationalError:
        # база извлечена версией без таблиц xdto_*: отсутствие состава пакета
        # не должно ломать сравнение остальных разделов объекта
        return {}
    props = {}
    for row in rows:
        props.setdefault(row[0], []).append(row[2:])

    def signature(tid):
        parts = []
        for pname, ptype, lower, upper, nill, form, nested, extra \
                in props.get(tid, []):
            parts.append(f'{pname}|{ptype}|{lower}|{upper}|{nill}|{form}|{extra}'
                         + (f'|{signature(nested)}' if nested else ''))
        return sha1(';'.join(parts))

    out = {name: (base or '', sha1(f'{facets}|{values}|{signature(tid)}'))
           for tid, (name, base, facets, values) in types.items() if name}
    if props.get(None):
        # свойства, объявленные в самом пакете вне типов
        out['(свойства пакета)'] = ('', signature(None))
    return out


def object_snapshot(conn, path):
    """Снимок объекта для сравнения; None, если объекта в базе нет."""
    row = conn.execute('SELECT id FROM meta_object WHERE path=?', (path,)).fetchone()
    return _object_snapshots(conn, (row[0],))[row[0]] if row else None


def _object_snapshots(conn, ids):
    """Снимки группы объектов. Код читается построчно, в снимке лежит хеш."""
    if not ids:
        return {}
    marks = ','.join('?' for _ in ids)
    snaps = {}
    forms = defaultdict(list)
    for oid, obj_type, type_ru, name, comment, header_json in conn.execute(
            'SELECT id, type, type_ru, name, comment, header_json FROM meta_object '
            f'WHERE id IN ({marks})', ids):
        snaps[oid] = {
            'type': obj_type, 'type_ru': type_ru, 'name': name, 'comment': comment or '',
            'attrs': {}, 'tabular': [], 'modules': {}, 'methods': {}, 'children': {},
            'skd': [], 'xdto': {}, **{section: {} for section in FORM_SECTIONS},
        }
        if obj_type in REGISTER_TYPES:
            snaps[oid]['kinds'] = register_field_kinds(header_json)
        if obj_type.endswith('Form'):
            forms[oid].append((oid, ''))
    for (oid,) in conn.execute(
            f'SELECT object_id FROM xdto_type WHERE object_id IN ({marks}) UNION '
            f'SELECT object_id FROM xdto_property WHERE object_id IN ({marks})', (*ids, *ids)):
        snaps[oid]['xdto'] = _xdto_snapshot(conn, oid)
    for oid, name, type_str, tab in conn.execute(
            'SELECT object_id, name, type_str, tabular FROM meta_attribute '
            f'WHERE object_id IN ({marks})', ids):
        kind = snaps[oid].get('kinds', {}).get(name) if not tab else None
        snaps[oid]['attrs'][(tab or '', name)] = (type_str or '', kind)
    for oid, name in conn.execute(
            f'SELECT object_id, name FROM meta_tabular WHERE object_id IN ({marks}) '
            'ORDER BY object_id, ord, id', ids):
        snaps[oid]['tabular'].append(name)
    for oid, code, ctx, body in conn.execute(
            'SELECT object_id, code_name, context, body FROM module '
            f'WHERE object_id IN ({marks})', ids):
        snaps[oid]['modules'][code] = (ctx or '', sha1(body), len(body or ''))
    for oid, code, mname, kind, sig, exp, dirs, desc, body in conn.execute(
            'SELECT m.object_id, m.code_name, t.name, t.kind, t.signature, '
            't.is_export, t.directives, t.description, CAST(t.body AS BLOB) FROM module m '
            'CROSS JOIN method t ON t.module_id=m.id '
            f'WHERE m.object_id IN ({marks})', ids):
        key = (code, mname.lower())
        snaps[oid]['methods'].setdefault(key, []).append(
            (mname, kind, sig or '', int(exp or 0), dirs or '',
             hashlib.sha1(body or b'').hexdigest(), desc or ''))
    for snap in snaps.values():
        for rows in snap['methods'].values():
            if len(rows) > 1:
                rows.sort()
    for fid, oid, name, typ in conn.execute(
            'SELECT id, parent_id, name, type FROM meta_object '
            f'WHERE parent_id IN ({marks}) ORDER BY parent_id, ord, id', ids):
        snaps[oid]['children'][(typ, name)] = None
        if typ.endswith('Form'):
            forms[fid].append((oid, name))
    for oid, query in conn.execute(
            f'SELECT object_id, query FROM skd_query WHERE object_id IN ({marks}) '
            'ORDER BY object_id, ord, id', ids):
        snaps[oid]['skd'].append(sha1(query))
    _load_form_sections(conn, snaps, forms)
    return snaps


def _load_form_sections(conn, snaps, forms):
    form_ids = list(forms)
    for start in range(0, len(form_ids), 256):
        batch = form_ids[start:start + 256]
        marks = ','.join('?' for _ in batch)
        for section, (key, columns, _labels) in FORM_SECTIONS.items():
            for fid, name, *values in conn.execute(
                    f'SELECT form_id, {key}, {", ".join(columns)} FROM {section} '
                    f'WHERE form_id IN ({marks}) ORDER BY form_id, ord, id', batch):
                for oid, form in forms[fid]:
                    snaps[oid][section].setdefault((form, name or ''), []).append(tuple(values))


def _split(left, right):
    """(только слева, только справа, общие с отличиями) по ключам словарей."""
    only_left = sorted(k for k in left if k not in right)
    only_right = sorted(k for k in right if k not in left)
    changed = sorted(k for k in left if k in right and left[k] != right[k])
    return only_left, only_right, changed


def _only_in(title):
    """Подпись «только в базе X»: алиас базы произвольный, склонять его нельзя."""
    return f'  только в базе «{title}»: '


def compute_diff(left, right, title_left='слева', title_right='справа',
                 fmt_type=None):
    """Вычислить структурированные различия двух снимков — единый источник.

    Возвращает список DiffItem(id, section, kind, description) БЕЗ обрезки:
    полноту выдачи обеспечивает пагинация format_diff, а не отброшенные
    элементы. None-снимки возвращают пустой список (вызывающий код сообщает
    об отсутствии объекта сам).

    :param fmt_type: функция показа типа реквизита (сервер передаёт ru_type_str)
    """
    if left is None or right is None:
        return []
    fmt = fmt_type or (lambda value: value)
    items = []

    def add(item_id, section, kind, description):
        items.append(DiffItem(item_id, section, kind, description))

    # тип объекта и комментарий
    if left['type'] != right['type']:
        add('type', 'type', 'changed',
            f'Тип объекта: {title_left} {left["type_ru"]} ({left["type"]})'
            f' / {title_right} {right["type_ru"]} ({right["type"]})')
    if left['name'] != right['name']:
        add('name', 'name', 'changed', f'Имя объекта: {left["name"]} -> {right["name"]}')
    if left['comment'] != right['comment']:
        add('comment', 'comment', 'changed',
            f'Комментарий: {title_left} "{left["comment"]}"'
            f' / {title_right} "{right["comment"]}"')
    # реквизиты и поля табличных частей
    only_l, only_r, changed = _split(left['attrs'], right['attrs'])
    for k in only_l:
        add(f'attrs:{_attr_id(k)}', 'attrs', 'only_left',
            _only_in(title_left) + _attr_str(k, left['attrs'][k], fmt))
    for k in only_r:
        add(f'attrs:{_attr_id(k)}', 'attrs', 'only_right',
            _only_in(title_right) + _attr_str(k, right['attrs'][k], fmt))
    for key in changed:
        lt, lk = left['attrs'][key]
        rt, rk = right['attrs'][key]
        bits = []
        if lt != rt:
            bits.append(f'тип {fmt(lt) or "?"} -> {fmt(rt) or "?"}')
        if lk != rk:
            bits.append(f'группа {lk or "?"} -> {rk or "?"}')
        label = '.'.join(part for part in key if part)
        add(f'attrs:{_attr_id(key)}', 'attrs', 'changed',
            f'  отличается {label}: ' + ', '.join(bits))
    # табличные части
    only_l, only_r, _ = _split({s: 1 for s in left['tabular']},
                               {s: 1 for s in right['tabular']})
    for s in only_l:
        add(f'tabular:{s}', 'tabular', 'only_left', _only_in(title_left) + s)
    for s in only_r:
        add(f'tabular:{s}', 'tabular', 'only_right', _only_in(title_right) + s)
    # типы XDTO-пакета
    only_l, only_r, changed = _split(left.get('xdto', {}), right.get('xdto', {}))
    for n in only_l:
        add(f'xdto:{n}', 'xdto', 'only_left', _only_in(title_left) + n)
    for n in only_r:
        add(f'xdto:{n}', 'xdto', 'only_right', _only_in(title_right) + n)
    for name in changed:
        lbase, lsha = left['xdto'][name]
        rbase, rsha = right['xdto'][name]
        bits = []
        if lbase != rbase:
            bits.append(f'базовый тип {lbase or "—"} -> {rbase or "—"}')
        if lsha != rsha:
            bits.append('состав свойств, ограничения или значения изменились')
        add(f'xdto:{name}', 'xdto', 'changed',
            f'  отличается {name}: ' + '; '.join(bits))
    # формы, команды и прочие подобъекты
    only_l, only_r, _ = _split(left['children'], right['children'])
    for kind, keys, title in (('only_left', only_l, title_left),
                              ('only_right', only_r, title_right)):
        for typ, name in keys:
            add(f'children:{typ}:{name}', 'children', kind,
                _only_in(title) + f'{name} ({typ})')
    for section, (_key, _columns, labels) in FORM_SECTIONS.items():
        old, new = left[section], right[section]
        only_l, only_r, changed = _split(old, new)
        for kind, keys in (('only_left', only_l), ('only_right', only_r),
                           ('changed', changed)):
            for key in keys:
                form, member = key
                label = '.'.join(part for part in (form, member or '(без имени)') if part)
                before = _form_details(labels, old.get(key), fmt)
                after = _form_details(labels, new.get(key), fmt)
                add(f'{section}:{form}:{member}', section, kind,
                    f'  {SECTION_NAMES[section]}, {label}: {before} -> {after}')
    # модули
    only_l, only_r, changed = _split(left['modules'], right['modules'])
    for c in only_l:
        add(f'modules:{c}', 'modules', 'only_left',
            _only_in(title_left) + f'{c} ({left["modules"][c][2]} симв.)')
    for c in only_r:
        add(f'modules:{c}', 'modules', 'only_right',
            _only_in(title_right) + f'{c} ({right["modules"][c][2]} симв.)')
    for code in changed:
        lctx, lsha, llen = left['modules'][code]
        rctx, rsha, rlen = right['modules'][code]
        bits = []
        if lctx != rctx:
            bits.append(f'контекст {lctx or "—"} -> {rctx or "—"}')
        if lsha != rsha:
            bits.append(f'текст изменился ({llen} -> {rlen} симв.)')
        add(f'modules:{code}', 'modules', 'changed',
            f'  отличается {code}: ' + '; '.join(bits))
    # методы
    only_l, only_r, changed = _split(left['methods'], right['methods'])
    for k in only_l:
        add(f'methods:{k[0]}:{k[1]}', 'methods', 'only_left',
            _only_in(title_left) + _method_str(k, left['methods'][k][0]))
    for k in only_r:
        add(f'methods:{k[0]}:{k[1]}', 'methods', 'only_right',
            _only_in(title_right) + _method_str(k, right['methods'][k][0]))
    for key in changed:
        old, new = left['methods'][key], right['methods'][key]
        if len(old) != 1 or len(new) != 1:
            add(f'methods:{key[0]}:{key[1]}', 'methods', 'changed',
                f'  изменились объявления {key[0]}.{old[0][0]} ({len(old)} -> {len(new)})')
            continue
        lname, lkind, lsig, lexp, ldirs, lsha, ldesc = old[0]
        rname, rkind, rsig, rexp, rdirs, rsha, rdesc = new[0]
        bits = []
        if lname != rname:
            bits.append(f'имя {lname} -> {rname}')
        if lsig != rsig:
            bits.append(f'сигнатура ({lsig}) -> ({rsig})')
        if lkind != rkind:
            bits.append(f'{lkind} -> {rkind}')
        if lexp != rexp:
            bits.append('Экспорт' if rexp else 'без Экспорт')
        if ldirs != rdirs:
            bits.append(f'директивы [{ldirs or "—"}] -> [{rdirs or "—"}]')
        if lsha != rsha:
            bits.append('тело изменилось')
        if ldesc != rdesc:
            bits.append('описание изменилось')
        add(f'methods:{key[0]}:{key[1]}', 'methods', 'changed',
            f'  отличается {key[0]}.{lname}: ' + '; '.join(bits))
    # запросы СКД
    if left['skd'] != right['skd']:
        add('skd', 'skd', 'changed',
            f'Запросы СКД: {title_left} {len(left["skd"])}, '
            f'{title_right} {len(right["skd"])}'
            + (' (состав или тексты различаются)'
               if len(left['skd']) == len(right['skd']) else ''))
    return items


def format_diff(items, limit=100, offset=0):
    """Страница описаний DiffItem с отметкой полноты.

    Пагинация — единственный механизм обрезки: объединение всех страниц
    содержит каждое различие ровно один раз, а футер сообщает, как получить
    продолжение.
    """
    limit = max(1, int(limit))
    offset = max(0, int(offset))
    total = len(items)
    if not total:
        return []
    if offset >= total:
        return [f'offset={offset} за пределами списка: всего различий '
                f'{total} — повторите с offset=0']
    end = min(offset + limit, total)
    page = [item.description for item in items[offset:end]]
    if offset > 0 or end < total:
        remaining = total - end
        page.append(f'… показано {offset + 1}–{end} из {total} различий'
                    + (f'; есть ещё {remaining} — следующий вызов с '
                       f'offset={end}' if remaining
                       else '; это все различия'))
    return page


RE_PARAM_ZNACH = re.compile(r'^(?:знач|val)\s+', re.IGNORECASE)


def normalized_lines(text, *, comments=None):
    """Построчная нормализация BSL для сравнения: лексический разбор, не regex.

    Комментарии убираются, пробелы вне литералов убираются; строковые литералы
    (включая многострочные с '|') и препроцессор сохраняются как есть — разные
    литералы не должны сравниваться как равные. Возвращает список той же длины,
    что и text.splitlines(): нормализованная строка либо None для пустой
    строки/чистого комментария.
    """
    text = text or ''
    masked, literals = scan(text, comments=comments)
    in_lit = bytearray(len(text))
    for start, end, _value in literals:
        in_lit[start:end] = b'\1' * (end - start)
    out = []
    cur = []
    for i, ch in enumerate(text):
        if ch == '\n':
            out.append(''.join(cur).strip() or None)
            cur = []
        elif in_lit[i]:
            cur.append(ch)
        elif masked[i] == ' ' and ch != ' ':
            continue  # символ комментария
        elif not ch.isspace():
            cur.append(ch)
    if text and not text.endswith('\n'):
        out.append(''.join(cur).strip() or None)
    return out


def _declaration_end(body):
    """Индекс последней строки объявления метода (до закрывающей скобки).

    Скобки считаются по маскированному тексту — литералы и комментарии не
    мешают. -1, если объявление не найдено (битый источник): тело целиком
    считается исполняемым текстом.
    """
    masked, _literals = scan(body or '')
    depth = 0
    seen_open = False
    for idx, line in enumerate(masked.splitlines()):
        for ch in line:
            if ch == '(':
                depth += 1
                seen_open = True
            elif ch == ')':
                depth -= 1
        if seen_open and depth <= 0:
            return idx
    return -1


def split_params_full(signature):
    """[(имя, значение по умолчанию или None, признак Знач)].

    В отличие от bsl_analyzer.split_params сохраняет значения по умолчанию:
    diff метода обязан показывать их изменение отдельно.
    """
    parts = []
    depth = 0
    in_str = False
    cur = []
    for ch in signature or '':
        if ch == '"':
            in_str = not in_str
        if not in_str:
            if ch in '([':
                depth += 1
            elif ch in ')]':
                depth -= 1
            elif ch == ',' and depth == 0:
                parts.append(''.join(cur))
                cur = []
                continue
        cur.append(ch)
    if cur:
        parts.append(''.join(cur))
    out = []
    for raw in parts:
        text = raw.strip()
        if not text:
            continue
        name, sep, default = text.partition('=')
        name, by_value = RE_PARAM_ZNACH.subn('', name.strip(), count=1)
        if not name:
            continue
        out.append((name, default.strip() if sep else None, bool(by_value)))
    return out


def _unified_code_diff(code_l, code_r, start_l, start_r, context):
    """Единый unified diff нормализованных строк: контекст общий, без дублей.

    code_* — списки (индекс строки в теле, оригинальная строка, нормализованная);
    номера строк в выводе — строки МОДУЛЯ (line_start + индекс). Контекстная
    строка печатается один раз с номерами обеих сторон.
    """
    matcher = difflib.SequenceMatcher(None, [n for _, _, n in code_l],
                                      [n for _, _, n in code_r], autojunk=False)
    ops = matcher.get_opcodes()
    changed = [op for op in ops if op[0] != 'equal']
    if not changed:
        return []
    # hunks: изменения ближе 2*context (в кодовых строках) сливаются в один
    groups = []
    cur = [changed[0]]
    for op in changed[1:]:
        if op[1] - cur[-1][2] <= 2 * context:
            cur.append(op)
        else:
            groups.append(cur)
            cur = [op]
    groups.append(cur)

    out = []
    for group in groups:
        a1 = max(0, group[0][1] - context)
        a2 = min(len(code_l), group[-1][2] + context)
        b1 = max(0, group[0][3] - context)
        b2 = min(len(code_r), group[-1][4] + context)
        span_l = (f'{start_l + code_l[a1][0]}–{start_l + code_l[a2 - 1][0]}'
                  if a2 > a1 else f'{start_l}')
        span_r = (f'{start_r + code_r[b1][0]}–{start_r + code_r[b2 - 1][0]}'
                  if b2 > b1 else f'{start_r}')
        out.append(f'@@ строки {span_l} | {span_r} @@')
        for tag, x1, x2, y1, y2 in ops:
            if tag == 'equal':
                shift = y1 - x1
                for k in range(max(x1, a1), min(x2, a2)):
                    li, txt, _ = code_l[k]
                    ri = code_r[k + shift][0]
                    out.append(f'  {start_l + li:4d} {start_r + ri:4d}  {txt}')
                continue
            if x2 < a1 or x1 > a2:
                continue  # изменение соседнего hunk'а
            if tag in ('replace', 'delete'):
                for k in range(x1, x2):
                    li, txt, _ = code_l[k]
                    out.append(f'- {start_l + li:4d}        {txt}')
            if tag in ('replace', 'insert'):
                for k in range(y1, y2):
                    ri, txt, _ = code_r[k]
                    out.append(f'+        {start_r + ri:4d}  {txt}')
    return out


def method_compare(row_left, row_right, context=3):
    """Сравнить две строки метода из базы (формат McpServer._method_row).

    Строка: kind, name, signature, directives, description, body, is_export,
    контекст модуля, line_start. Объявление (параметры и значения по умолчанию,
    Экспорт, директивы) отделяется от исполняемого текста, а комментарии и
    форматирование — от кода (feedback п.2): добавление только Экспорт не
    считается изменением исполняемого тела. Возвращает словарь для
    format_method_compare.
    """
    (kind_l, _name_l, sig_l, dirs_l, desc_l, body_l, exp_l,
      ctx_l, start_l) = row_left
    (kind_r, _name_r, sig_r, dirs_r, desc_r, body_r, exp_r,
      ctx_r, start_r) = row_right
    body_l, body_r = body_l or '', body_r or ''
    start_l, start_r = start_l or 1, start_r or 1

    # -- объявление: параметры и значения по умолчанию, Экспорт, директивы
    params_l = split_params_full(sig_l)
    params_r = split_params_full(sig_r)
    definitions_l = {n.lower(): (default, mode) for n, default, mode in params_l}
    definitions_r = {n.lower(): (default, mode) for n, default, mode in params_r}
    added = [n for n, *_ in params_r if n.lower() not in definitions_l]
    removed = [n for n, *_ in params_l if n.lower() not in definitions_r]
    defaults = [(n, definitions_l[n.lower()][0], default)
                for n, default, _mode in params_r
                if n.lower() in definitions_l and definitions_l[n.lower()][0] != default]
    modes = [(n, definitions_l[n.lower()][1], mode)
             for n, _default, mode in params_r
             if n.lower() in definitions_l and definitions_l[n.lower()][1] != mode]
    common_l = [n for n in definitions_l if n in definitions_r]
    common_r = [n for n in definitions_r if n in definitions_l]
    order_changed = common_l != common_r
    exp_l, exp_r = int(exp_l or 0), int(exp_r or 0)
    export = (exp_l, exp_r) if exp_l != exp_r else None
    dl = [d.strip() for d in (dirs_l or '').splitlines() if d.strip()]
    dr = [d.strip() for d in (dirs_r or '').splitlines() if d.strip()]
    directives = (dl, dr) if dl != dr else None
    kind = (kind_l, kind_r) if kind_l != kind_r else None
    async_l, async_r = bool(RE_ASYNC.match(body_l)), bool(RE_ASYNC.match(body_r))
    async_mode = (async_l, async_r) if async_l != async_r else None
    module_context = (ctx_l or '', ctx_r or '') if (ctx_l or '') != (ctx_r or '') else None

    # -- исполняемый текст: тело без объявления, литералы и препроцессор целы
    lines_l, lines_r = body_l.splitlines(), body_r.splitlines()
    comments_l = [s.strip() for s in (desc_l or '').splitlines() if s.strip()]
    comments_r = [s.strip() for s in (desc_r or '').splitlines() if s.strip()]
    norms_l = normalized_lines(body_l, comments=comments_l)
    norms_r = normalized_lines(body_r, comments=comments_r)
    base_l = _declaration_end(body_l) + 1
    base_r = _declaration_end(body_r) + 1
    code_l = [(i, lines_l[i], norms_l[i])
              for i in range(base_l, len(lines_l)) if norms_l[i] is not None]
    code_r = [(i, lines_r[i], norms_r[i])
              for i in range(base_r, len(lines_r)) if norms_r[i] is not None]
    body_diff = _unified_code_diff(code_l, code_r, start_l, start_r,
                                   max(0, int(context)))

    # -- комментарии и форматирование отдельно от кода
    comments_changed = comments_l != comments_r
    comment_lines = []
    if comments_changed:
        for tag, x1, x2, y1, y2 in difflib.SequenceMatcher(
                None, comments_l, comments_r, autojunk=False).get_opcodes():
            if tag == 'equal':
                continue
            comment_lines.extend(f'- {comments_l[k]}' for k in range(x1, x2))
            comment_lines.extend(f'+ {comments_r[k]}' for k in range(y1, y2))

    decl_changed = bool(added or removed or defaults or modes or order_changed
                        or export or directives or kind or async_mode or module_context)
    return {
        'params': {'added': added, 'removed': removed, 'defaults': defaults,
                   'modes': modes, 'order_changed': order_changed},
        'export': export,
        'directives': directives,
        'kind': kind,
        'async': async_mode,
        'module_context': module_context,
        'body_diff': body_diff,
        'comments_changed': comments_changed,
        'comment_lines': comment_lines,
        'formatting_only': body_l != body_r and not body_diff
        and not comments_changed and not decl_changed,
        'identical': not decl_changed and not body_diff
        and not comments_changed and body_l == body_r,
    }


def format_method_compare(res, title_left='слева', title_right='справа'):
    """Строки выдачи method_compare: объявление, исполняемый текст, комментарии.

    Разделы отдельны: изменение только Экспорт или только комментариев не
    выглядит как изменение исполняемого тела.
    """
    if res['identical']:
        return ['Различий нет: методы идентичны']
    out = []
    decl = []
    p = res['params']
    if p['added']:
        decl.append(f'добавлены параметры в {title_right}: '
                    + ', '.join(p['added']))
    if p['removed']:
        decl.append(f'удалены параметры в {title_right}: '
                    + ', '.join(p['removed']))
    for name, old, new in p['defaults']:
        decl.append(f'значение по умолчанию {name}: {old or "—"} -> {new or "—"}')
    for name, old, new in p['modes']:
        mode = {True: 'по значению (Знач)', False: 'по ссылке'}
        decl.append(f'передача параметра {name}: {mode[old]} -> {mode[new]}')
    if p['order_changed']:
        decl.append('изменён порядок параметров')
    if res['kind']:
        decl.append(f'{res["kind"][0]} -> {res["kind"][1]}')
    if res['async']:
        decl.append('признак Асинх изменился')
    if res['module_context']:
        old, new = res['module_context']
        decl.append(f'контекст модуля: {old or "—"} -> {new or "—"}')
    if res['export']:
        decl.append('Экспорт: {} -> {}'.format(
            'задан' if res['export'][0] else 'не задан',
            'задан' if res['export'][1] else 'не задан'))
    if res['directives']:
        decl.append(f'директивы: [{", ".join(res["directives"][0]) or "—"}]'
                    f' -> [{", ".join(res["directives"][1]) or "—"}]')
    if decl:
        out.append('Объявление:')
        out.extend(f'  {line}' for line in decl)
    if res['body_diff']:
        out.append('Исполняемый текст (комментарии и пробелы вне литералов '
                   'изменением не считаются):')
        out.extend(res['body_diff'])
    else:
        out.append('Исполняемый текст: без изменений')
    if res['comments_changed']:
        out.append('Комментарии и описание:')
        out.extend(f'  {line}' for line in res['comment_lines'][:12])
        if len(res['comment_lines']) > 12:
            out.append(f'  … и ещё {len(res["comment_lines"]) - 12} строк '
                       'комментариев')
    if res['formatting_only']:
        out.append('Изменено только форматирование: код и комментарии те же')
    return out


def _object_inventory(conn):
    return {path: (oid, typ, type_ru, uuid)
            for oid, path, typ, type_ru, uuid in conn.execute(
                'SELECT id, path, type, type_ru, uuid FROM meta_object')}


def _same_configuration(conn_left, conn_right):
    sql = "SELECT root_uuid FROM source WHERE root_type='Configuration' ORDER BY id LIMIT 1"
    left = conn_left.execute(sql).fetchone()
    right = conn_right.execute(sql).fetchone()
    return bool(left and right and left[0] and right[0] and left[0].lower() == right[0].lower())


def _match_objects(left, right, same_configuration):
    """Соответствия сначала по уникальному UUID одного типа, затем по пути."""
    pairs = {}
    if same_configuration:
        def unique_uuids(objects):
            uuids = defaultdict(list)
            for path, (_oid, typ, _label, uuid) in objects.items():
                if path and uuid:
                    uuids[uuid.lower()].append((path, typ))
            return {uuid: rows[0] for uuid, rows in uuids.items() if len(rows) == 1}

        old_ids, new_ids = unique_uuids(left), unique_uuids(right)
        for uuid, (path, typ) in old_ids.items():
            other = new_ids.get(uuid)
            if other and other[1] == typ:
                pairs[path] = other[0]
    used = set(pairs.values())
    pairs.update((path, path) for path in left.keys() & right.keys()
                 if path not in pairs and path not in used)
    return pairs


def _snapshot_pairs(conn_left, conn_right, left, right, pairs):
    # За раз держим в памяти только одну группу снимков с хешами исходников.
    for start in range(0, len(pairs), 128):
        batch = pairs[start:start + 128]
        old = _object_snapshots(conn_left, [left[path][0] for path, _ in batch])
        new = _object_snapshots(conn_right, [right[path][0] for _, path in batch])
        for path, other in batch:
            yield path, other, old[left[path][0]], new[right[other][0]]


def _object_changes(conn_left, conn_right, left, right, pairs):
    for path, other, old, new in _snapshot_pairs(
            conn_left, conn_right, left, right,
            sorted(pairs.items(), key=lambda pair: left[pair[0]][0])):
        changes = compute_diff(old, new)
        if changes or path != other:
            yield {
                'path': path, 'path_left': path, 'path_right': other,
                'type_ru': new['type_ru'],
                'kind': 'renamed' if path != other else 'changed',
                'sections': dict(Counter(it.section for it in changes)),
                'modules_diff': len(new['modules']) - len(old['modules']),
                'diffs_count': len(changes),
            }


def configuration_changes(conn_left, conn_right, mode):
    """Сводка по количеству модулей или список изменений по содержимому."""
    if mode not in ('summary', 'detailed'):
        raise ValueError(f'неизвестный режим сравнения: {mode}')
    left, right = _object_inventory(conn_left), _object_inventory(conn_right)
    pairs = _match_objects(left, right, mode == 'detailed'
                           and _same_configuration(conn_left, conn_right))
    only_left = left.keys() - pairs.keys()
    only_right = right.keys() - set(pairs.values())
    tables = {'attrs': 'meta_attribute', 'modules': 'module',
              'methods': 'method', 'skd': 'skd_query'}
    summary = {'objects': f'{len(left)} / {len(right)}'}
    for key, table in tables.items():
        counts = [conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                  for conn in (conn_left, conn_right)]
        summary[key] = f'{counts[0]} / {counts[1]}'
    summary.update(only_left=len(only_left), only_right=len(only_right))

    if mode == 'detailed':
        rows = list(_object_changes(conn_left, conn_right, left, right, pairs))
        summary['renamed'] = sum(row['kind'] == 'renamed' for row in rows)
        summary['changed'] = len(rows)
        for paths, inventory, side, kind in ((only_left, left, 'left', 'removed'),
                                             (only_right, right, 'right', 'added')):
            for path in paths:
                rows.append({'path': path, f'path_{side}': path,
                             f'path_{"right" if side == "left" else "left"}': None,
                             'type_ru': inventory[path][2], 'kind': kind,
                             'sections': {}})
        rows.sort(key=lambda row: (row['path'], row['kind']))
    else:
        sql = 'SELECT object_id, COUNT(*) FROM module GROUP BY object_id'
        old, new = (dict(conn.execute(sql)) for conn in (conn_left, conn_right))
        rows = []
        for path in pairs:
            delta = new.get(right[path][0], 0) - old.get(left[path][0], 0)
            if delta:
                rows.append({'path': path, 'type_ru': right[path][2],
                             'modules_diff': delta, 'diffs_count': abs(delta)})
        rows.sort(key=lambda row: (-row['diffs_count'], row['path']))
        summary['changed'] = len(rows)

    return summary, rows


def config_diff(conn_left, conn_right, title_left='слева', title_right='справа',
                limit=50, offset=0, mode='summary'):
    summary, rows = configuration_changes(conn_left, conn_right, mode)
    limit, offset = min(200, max(1, int(limit))), max(0, int(offset))
    return {'summary': summary, 'changed_objects': rows[offset:offset + limit],
            'total_changed': len(rows), 'offset': offset, 'limit': limit}


def _attr_id(key):
    tabular, name = key
    return f'{tabular}:{name}' if tabular else name


def _attr_str(key, value, fmt):
    tabular, name = key
    tstr, kind = value
    return (f'{name}: {fmt(tstr) or "?"}'
            + (f' [табчасть {tabular}]' if tabular else '')
            + (f' ({kind.lower()})' if kind and kind in REGISTER_KINDS else ''))


def _method_str(key, value):
    name, kind, sig, exp, dirs, _digest, _description = value
    return (f'{key[0]}::{kind} {name}({sig})'
            + (' Экспорт' if exp else '')
            + (f' [{dirs}]' if dirs else ''))


def _form_details(labels, rows, fmt):
    if not rows:
        return '—'
    def field(label, value):
        if value is None:
            value = '—'
        elif label == 'тип':
            value = fmt(value) or '—'
        return f'{label}={value}'

    return ' / '.join(', '.join(field(label, value) for label, value in zip(labels, values))
                      for values in rows)


def object_paths(conn):
    """{path: (type, type_ru, name)} всех объектов базы, кроме корневого."""
    return {path: (typ, ru, name) for path, typ, ru, name in conn.execute(
        "SELECT path, type, type_ru, name FROM meta_object WHERE path <> ''")}


def path_set(conn):
    """Множество путей всех объектов базы, кроме корневого.

    Для основной конфигурации в split_extension нужны только сами пути —
    незачем тянуть type/type_ru/name и строить из них словарь на сотни
    тысяч записей, который потом используется лишь как `p in base`.
    """
    return {path for path, in conn.execute(
        "SELECT path FROM meta_object WHERE path <> ''")}


def external_refs(conn):
    """Имена объектов, на которые ссылается база, но не разрешает в себе.

    В расширении типы реквизитов, указывающие на основную конфигурацию,
    хранятся как 'Ссылка: Имя' без пути: самого объекта в базе расширения нет.
    """
    names = {}
    for tstr, in conn.execute(
            'SELECT DISTINCT type_str FROM meta_attribute '
            "WHERE type_str LIKE '%Ссылка%'"):
        for ref in RE_REF.findall(tstr or ''):
            ref = ref.strip()
            if ref and '/' not in ref and '.' not in ref:
                names.setdefault(ref, 0)
                names[ref] += 1
    return names


def resolve_in_base(conn_base, names, limit=MAX_ITEMS):
    """Куда в основной базе ведут неразрешённые имена: [(имя, путь, тип_ru)]."""
    found = []
    for name in sorted(names):
        rows = conn_base.execute(
            'SELECT path, type_ru FROM meta_object WHERE name=? '
            "AND path <> '' AND path NOT LIKE '%/%/%' LIMIT 2",
            (name,)).fetchall()
        if len(rows) == 1:
            path, label = rows[0]
            found.append((name, path, label))
        else:
            found.append((name, None, 'несколько одноимённых объектов' if rows else None))
        if len(found) >= limit:
            break
    return found


def extension_methods(conn, path=None):
    """Методы базы: (path, code_name, имя, kind, директивы, Экспорт).

    С path запрос ведётся от meta_object через CROSS JOIN — в SQLite это
    подсказка порядку соединения. Без неё планировщик сканирует всю таблицу
    method и применяет фильтр по пути последним: на базе УНФ (241566 методов)
    это 325 мс на запрос вместо 2,6 мс.
    """
    if path:
        sql = ('SELECT o.path, m.code_name, t.name, t.kind, t.directives, '
               't.is_export FROM meta_object o '
               'CROSS JOIN module m ON m.object_id=o.id '
               'CROSS JOIN method t ON t.module_id=m.id '
               'WHERE o.path=? ORDER BY m.code_name, t.ord')
        return list(conn.execute(sql, (path,)))
    sql = ('SELECT o.path, m.code_name, t.name, t.kind, t.directives, '
           't.is_export FROM method t JOIN module m ON m.id=t.module_id '
           'JOIN meta_object o ON o.id=m.object_id '
           'ORDER BY o.path, m.code_name, t.ord')
    return list(conn.execute(sql))


def method_keys(conn, oid):
    """{(code_name, имя в нижнем регистре)} методов объекта.

    По id объекта используются индексы module.object_id и method.module_id.
    """
    return {(code, name.lower()) for code, name in conn.execute(
        'SELECT m.code_name, t.name FROM module m '
        'CROSS JOIN method t ON t.module_id=m.id WHERE m.object_id=?', (oid,))}


def attribute_lines(conn, path):
    """[(имя, тип, табличная часть)] реквизитов объекта в порядке объявления."""
    return list(conn.execute(
        'SELECT a.name, a.type_str, a.tabular FROM meta_attribute a '
        'JOIN meta_object o ON o.id=a.object_id WHERE o.path=? ORDER BY a.ord',
        (path,)))


def split_extension(conn_ext, conn_base):
    """(новые объекты расширения, заимствованные из основной конфигурации).

    Оба списка — словари {path: (type, type_ru, name)}; заимствованным считается
    объект, который есть в основной базе под тем же путём (расширение сохраняет
    имя замещаемого объекта, префикс получают только новые).
    """
    ext = object_paths(conn_ext)
    base = path_set(conn_base)
    new = {p: v for p, v in ext.items() if p not in base}
    borrowed = {p: v for p, v in ext.items() if p in base}
    return new, borrowed


def parse_intercepts(directives):
    """[(директива, имя целевого метода)] из текста директив метода.

    Директивы перехвата расширения: &Вместо("Х"), &После("Х"), &Перед("Х"),
    &ИзменениеИКонтроль("Х"). Контекстные директивы (&НаСервере и т.п.)
    перехватами не являются.
    """
    return [(kind, name)
            for kind, name in RE_INTERCEPT.findall(directives or '')]


def _intercept_targets(conn, oid):
    """Модули объекта и цели перехвата в формате _method_row."""
    modules = set()
    rows = {}
    for code, kind, name, sig, dirs, desc, body, exp, ctx, start \
            in conn.execute(
                'SELECT m.code_name, mt.kind, mt.name, mt.signature,'
                ' mt.directives, mt.description, mt.body, mt.is_export,'
                ' m.context, mt.line_start'
                 ' FROM module m LEFT JOIN method mt ON mt.module_id = m.id'
                 ' WHERE m.object_id = ?', (oid,)):
        modules.add(code)
        if name is not None:
            rows.setdefault((code, name.lower()), []).append(
                (kind, name, sig, dirs, desc, body, exp, ctx, start))
    return modules, rows


def _find_target(candidates, code, target):
    """Цель однозначна, только если метод есть ровно один раз в нужном модуле."""
    if candidates is None:
        return 'объект отсутствует', None
    modules, methods = candidates
    if code not in modules:
        return 'модуль отсутствует', None
    rows = methods.get((code, target.lower()), ())
    if not rows:
        return 'метод отсутствует', None
    if len(rows) != 1:
        return 'найдено несколько объявлений метода', None
    if not rows[0][5]:
        return 'тело метода не извлечено', rows[0]
    return 'найдена', rows[0]


def release_verdict(cmp_res):
    """Короткий вердикт по method_compare: чем метод изменился между релизами."""
    bits = []
    if cmp_res['body_diff']:
        bits.append('исполняемый текст')
    p = cmp_res['params']
    if p['added'] or p['removed'] or p['defaults'] or p['modes'] or p['order_changed']:
        bits.append('параметры')
    if cmp_res['export']:
        bits.append('Экспорт')
    if cmp_res['directives']:
        bits.append('директивы')
    if cmp_res['kind']:
        bits.append('вид метода')
    if cmp_res['async']:
        bits.append('признак Асинх')
    if cmp_res['module_context']:
        bits.append('контекст модуля')
    if cmp_res['comments_changed']:
        bits.append('комментарии')
    if bits:
        return 'изменилось: ' + ', '.join(bits)
    if cmp_res['formatting_only']:
        return 'изменилось только форматирование'
    return 'без изменений'


def _interface_changes(result):
    params = result['params']
    labels = {'kind': 'вид метода', 'async': 'Асинх', 'export': 'Экспорт',
              'directives': 'директивы', 'module_context': 'контекст модуля'}
    changes = [label for key, label in labels.items() if result[key]]
    if any(params.values()):
        changes.append('параметры')
    return changes


def intercept_matrix(conn_ext, conn_base, conn_base_new=None):
    """Перехваты с состоянием цели каждого релиза и собственные методы."""
    old_objects = _object_inventory(conn_base)
    new_objects = _object_inventory(conn_base_new) if conn_base_new is not None else None
    ext_objects = _object_inventory(conn_ext)
    by_path = defaultdict(list)
    for path, code, name, kind, dirs, _export in extension_methods(conn_ext):
        intercepts = parse_intercepts(dirs)
        if path in old_objects or intercepts or (new_objects and path in new_objects):
            by_path[path].append((code, name, kind, intercepts))

    rows, own, missing = [], [], []
    for path, methods in by_path.items():
        has_intercepts = any(intercepts for _, _, _, intercepts in methods)
        if has_intercepts:
            old = (_intercept_targets(conn_base, old_objects[path][0])
                   if path in old_objects else None)
            new = (_intercept_targets(conn_base_new, new_objects[path][0])
                   if new_objects is not None and path in new_objects else None)
        control = None
        if path not in old_objects:
            base_keys = set()
        elif has_intercepts:
            base_keys = old[1].keys()
        else:
            base_keys = method_keys(conn_base, old_objects[path][0])
        for code, name, kind, intercepts in methods:
            if not intercepts:
                own.append((path, code, name, (code, name.lower()) in base_keys))
                continue
            for directive, target in intercepts:
                old_status, old_row = _find_target(old, code, target)
                item = {'path': path, 'code': code, 'method': name, 'kind': kind,
                        'directive': directive, 'target': target, 'old_status': old_status}
                if new_objects is not None:
                    new_status, new_row = _find_target(new, code, target)
                    item['new_status'] = new_status
                    if old_status == new_status == 'найдена':
                        diff = method_compare(old_row, new_row, context=0)
                        item['releases'] = release_verdict(diff)
                        item['interface_changes'] = _interface_changes(diff)
                        if old_row[2] != new_row[2]:
                            item['signatures'] = (old_row[2] or '', new_row[2] or '')
                    else:
                        item['releases'] = f'старый релиз — {old_status}, новый — {new_status}'
                if directive.lower() == 'изменениеиконтроль' and old_status == 'найдена':
                    if control is None:
                        control = _intercept_targets(conn_ext, ext_objects[path][0])
                    ext_status, ext_row = _find_target(control, code, name)
                    if ext_status != 'найдена':
                        item['control'] = ext_status
                    else:
                        diff = method_compare(old_row, ext_row, context=0)
                        parts = []
                        if diff['body_diff']:
                            plus = sum(line.startswith('+') for line in diff['body_diff'])
                            minus = sum(line.startswith('-') for line in diff['body_diff'])
                            parts.append(f'тело +{plus}/-{minus} строк')
                        if any(diff['params'].values()):
                            parts.append('параметры')
                        if diff['export']:
                            parts.append('Экспорт')
                        if diff['kind']:
                            parts.append('вид метода')
                        if diff['async']:
                            parts.append('Асинх')
                        if diff['comments_changed']:
                            parts.append('комментарии')
                        if diff['formatting_only']:
                            parts.append('форматирование')
                        item['control'] = ', '.join(parts) or 'содержимое совпадает'
                (rows if old_row is not None else missing).append(item)
    return rows, own, missing


def _named_objects(inventory):
    names = defaultdict(list)
    for path, (_oid, typ, _label, _uuid) in inventory.items():
        if path.count('/') == 1:
            names[(typ, path.rsplit('/', 1)[1].lower())].append(path)
    return {key: paths[0] for key, paths in names.items() if len(paths) == 1}


def _extension_code_sites(conn, old_names):
    """Места прямых обращений к метаданным и методам общих модулей."""
    local_common_methods = {
        (path.rsplit('/', 1)[-1].lower(), name.lower())
        for path, _, name, _, _, _ in extension_methods(conn)
        if path.startswith('CommonModule/')
    }
    sql = ('SELECT o.path, m.code_name, t.name, t.signature, t.line_start, t.body '
           'FROM meta_object o JOIN module m ON m.object_id=o.id '
           'JOIN method t ON t.module_id=m.id ORDER BY o.path, m.code_name, t.ord')
    for source, code, name, signature, start, body in conn.execute(sql):
        if not body:
            continue
        report = analyze(body, params=split_params(signature), self_name=name, all_sites=True)
        for manager, obj, line, _path in report['metadata']:
            path = old_names.get((BSL_MANAGERS[manager.lower()], obj.lower()))
            if path:
                yield path, None, (source, code, name, (start or 1) + line - 1)
        for module, method, line, _state in report['modules']:
            if (module.lower(), method.lower()) in local_common_methods:
                continue
            path = old_names.get(('CommonModule', module.lower()))
            if path:
                yield path, method, (source, code, name, (start or 1) + line - 1)


def _call_change(old, new, method):
    """Что изменилось у вызываемого метода и его модуля."""
    if method is None:
        sections = ('type', 'name', 'attrs', 'tabular', 'children')
        return ', '.join(SECTION_NAMES[key] for key in sections if old[key] != new[key])

    def matching(snap):
        return [(code, row) for (code, name), rows in snap['methods'].items()
                if name == method.lower() for row in rows]

    before, after = matching(old), matching(new)
    if len(before) != 1:
        return ''
    code, old_method = before[0]
    if not after:
        return 'метод отсутствует в новом релизе'
    if len(after) > 1:
        return 'в новом релизе несколько объявлений метода'
    new_code, new_method = after[0]
    if new_code != code:
        return f'метод перемещён из {code} в {new_code}'
    changes = []
    if old_method[1:5] != new_method[1:5]:
        changes.append('изменилось объявление')
    if old['modules'][code][0] != new['modules'][code][0]:
        changes.append('изменился контекст модуля')
    if old_method[5] != new_method[5]:
        changes.append('изменился исходник метода')
    return ', '.join(changes)


def _extension_compatibility(conn_ext, old_conn, new_conn, borrowed, added, fmt, limit):
    old, new = _object_inventory(old_conn), _object_inventory(new_conn)
    same = _same_configuration(old_conn, new_conn)
    pairs = _match_objects(old, new, same)
    sites = defaultdict(dict)
    for target, method, location in _extension_code_sites(conn_ext, _named_objects(old)):
        sites[target][(method, location)] = None
    paths = borrowed.keys() | sites.keys()
    borrowed_changes, affected = [], []

    def record_site(path, method, location, change):
        obj, code, name, line = location
        target = fmt(path) + ('.' + method if method else '')
        affected.append(f'  {fmt(obj)} ({code})::{name}, строка {line} → {target} — {change}')

    for path in sorted(paths - pairs.keys()):
        if path in borrowed:
            borrowed_changes.append(f'  {fmt(path)} — отсутствует в новом релизе')
        for method, location in sites[path]:
            record_site(path, method, location, 'объект отсутствует в новом релизе')

    matched = [(path, pairs[path]) for path in sorted(paths & pairs.keys())]
    for path, other, before, after in _snapshot_pairs(old_conn, new_conn, old, new, matched):
        rename = f'путь изменён на {fmt(other)}' if path != other else ''
        if path in borrowed:
            sections = dict.fromkeys(item.section for item in compute_diff(before, after))
            changes = [SECTION_NAMES[section] for section in sections]
            if rename or changes:
                what = ', '.join(filter(None, (rename, ', '.join(changes))))
                borrowed_changes.append(f'  {fmt(path)} — {what}')
        for method, location in sites[path]:
            change = _call_change(before, after, method)
            if rename or change:
                record_site(path, method, location, ', '.join(filter(None, (rename, change))))

    collisions = [f'  {fmt(path)}' for path in sorted(added.keys() & new.keys())]
    out = ['\nСовместимость с новым релизом основной конфигурации:']
    if not same:
        out.append('  Общий UUID конфигурации не подтверждён. Объекты сопоставлены по путям.')
    for label, rows in (('Изменения заимствованных объектов', borrowed_changes),
                        ('Совпадения новых объектов расширения с новым релизом', collisions),
                        ('Места кода расширения с изменившимися зависимостями', affected)):
        out.append(f'{label} ({len(rows)}):')
        out.extend(rows[:limit] or ['  нет'])
        if len(rows) > limit:
            out.append(f'  … и ещё {len(rows) - limit}')
    out.append('  Проверены прямые обращения в телах методов. Динамические имена, '
               'запросы и фактическое выполнение расширения требуют отдельной проверки.')
    return out


def extension_report(conn_ext, conn_base, conn_base_new=None, fmt=str,
                     prefix=None, limit=MAX_ITEMS, fmt_type=None):
    """Разделы отчёта «что делает расширение»: объекты, методы, реквизиты.

    :param conn_base_new: новый релиз основной конфигурации — с ним матрица
        перехватов показывает изменение каждой цели между двумя релизами
    :param fmt: функция показа пути (сервер передаёт ru_path)
    :param prefix: префикс имён расширения из его заголовка ('Расш1_')
    :param fmt_type: функция показа типа реквизита (сервер передаёт ru_type_str)
    """
    show_type = fmt_type or (lambda value: value)
    # limit уходит в срезы списков: отрицательный отрезал бы последний элемент
    # и одновременно напечатал «… и ещё N»
    limit = max(1, int(limit))
    new, borrowed = split_extension(conn_ext, conn_base)
    out = [f'Новые объекты расширения ({len(new)}):',
           '  Новый или заимствованный объект определяется по совпадению пути в базах.']
    if not new:
        out.append('  нет')
    # считаем по всем новым объектам, а не по показанной странице: иначе
    # «N из M» относится только к первым limit объектам и вводит в заблуждение
    prefixed = sum(1 for _typ, _ru, name in new.values()
                   if prefix and name.startswith(prefix))
    for path in sorted(new)[:limit]:
        typ, type_ru, name = new[path]
        mark = f' [префикс {prefix}]' if prefix and name.startswith(prefix) \
            else ''
        out.append(f'  {fmt(path)} — {type_ru} ({typ}){mark}')
    if len(new) > limit:
        out.append(f'  … и ещё {len(new) - limit}')
    if prefix and new:
        out.append(f'  с префиксом расширения: {prefixed} из {len(new)}')

    out.append(f'\nЗаимствованные объекты ({len(borrowed)}):')
    if not borrowed:
        out.append('  нет')
    for path in sorted(borrowed)[:limit]:
        typ, type_ru, name = borrowed[path]
        out.append(f'  {fmt(path)} — {type_ru} ({typ})')
    if len(borrowed) > limit:
        out.append(f'  … и ещё {len(borrowed) - limit}')

    out.append('\nМетоды расширения (перехваты, цели и их состояние):')
    matrix, own_methods, missing_targets = intercept_matrix(
        conn_ext, conn_base, conn_base_new)
    by_path = {}
    for item in matrix:
        by_path.setdefault(item['path'], []).append(item)
    shown_objects = 0
    for path in sorted(by_path):
        shown_objects += 1
        if shown_objects > limit:
            # потолок по числу объектов: без него отчёт о расширении с тысячами
            # заимствований уходит в контекст модели десятками тысяч строк
            continue
        out.append(f'  {fmt(path)}:')
        items = by_path[path]
        for it in items[:limit]:
            verb = INTERCEPT_VERBS.get(it['directive'].lower(),
                                       'перехватывает целевой метод')
            out.append(f'    {it["code"]}::{it["kind"]} {it["method"]}() '
                       f'[&{it["directive"]}("{it["target"]}")] — {verb}')
            if it['old_status'] != 'найдена':
                out.append(f'      ! {it["old_status"]}')
            if it.get('releases'):
                out.append(f'      цель между релизами: {it["releases"]}')
            if it.get('interface_changes'):
                out.append('      проверьте совместимость объявления: '
                           + ', '.join(it['interface_changes']))
            if it.get('signatures'):
                old_sig, new_sig = it['signatures']
                out.append(f'      параметры: ({old_sig}) -> ({new_sig})')
            if it.get('control'):
                out.append(f'      вставки/удаления относительно '
                           f'контрольного текста: {it["control"]}')
        if len(items) > limit:
            out.append(f'    … и ещё {len(items) - limit} перехватов')
    if not matrix and not missing_targets:
        out.append('  перехватов директивами нет')
    elif shown_objects > limit:
        out.append(f'  … и ещё {shown_objects - limit} объектов с перехватами '
                   '(увеличьте limit)')
    if own_methods:
        out.append('\nСобственные методы расширения (не перехватывают цель):')
        for path, code, name, name_in_base in own_methods[:limit]:
            note = (' — имя совпадает со штатным методом, но директивы '
                    'перехвата нет' if name_in_base else '')
            out.append(f'  {fmt(path)}: {code}::{name}{note}')
        if len(own_methods) > limit:
            out.append(f'  … и ещё {len(own_methods) - limit}')
    if missing_targets:
        out.append('\nОтсутствующие или неоднозначные цели в исходном релизе:')
        for it in missing_targets[:limit]:
            out.append(f'  {fmt(it["path"])}: {it["code"]}::{it["method"]}() '
                       f'[&{it["directive"]}("{it["target"]}")] — {it["old_status"]}')
            if it.get('new_status'):
                out.append(f'      новый релиз — {it["new_status"]}')
        if len(missing_targets) > limit:
            out.append(f'  … и ещё {len(missing_targets) - limit}')

    out.append('\nРеквизиты и поля, добавленные расширением:')
    added_total = 0
    objects_with_added = 0
    for path in sorted(new) + sorted(borrowed):
        base_attrs = {(tab or '', name) for name, _, tab in attribute_lines(conn_base, path)} \
            if path in borrowed else set()
        added = [(n, t, tab) for n, t, tab in attribute_lines(conn_ext, path)
                 if (tab or '', n) not in base_attrs]
        if not added:
            continue
        added_total += len(added)
        objects_with_added += 1
        if objects_with_added > limit:
            continue
        out.append(f'  {fmt(path)}:')
        for name, tstr, tab in added[:limit]:
            out.append(f'    + {name}: {show_type(tstr) or "?"}'
                       + (f' [табчасть {tab}]' if tab else ''))
        if len(added) > limit:
            out.append(f'    … и ещё {len(added) - limit}')
    if not added_total:
        out.append('  нет')
    elif objects_with_added > limit:
        out.append(f'  … и ещё {objects_with_added - limit} объектов '
                   f'(всего добавленных полей: {added_total}; увеличьте limit)')

    out.append('\nВнешние зависимости (ссылки на объекты вне расширения):')
    refs = external_refs(conn_ext)
    if not refs:
        out.append('  по типам реквизитов не обнаружены')
    resolved = resolve_in_base(conn_base, refs, limit=limit)
    for name, path, type_ru in resolved:
        if path:
            out.append(f'  {name} -> {fmt(path)} ({type_ru})')
        else:
            out.append(f'  {name} -> {type_ru or "в основной базе не найден"}')
    if len(refs) > len(resolved):
        # без этой строки обрезанный список внешних имён выглядит полным
        out.append(f'  … и ещё {len(refs) - len(resolved)} имён '
                   '(увеличьте limit)')
    if conn_base_new is not None:
        out.extend(_extension_compatibility(conn_ext, conn_base, conn_base_new,
                                            borrowed, new, fmt, limit))
    return out
