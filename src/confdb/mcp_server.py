"""1confdb-knw — MCP-сервер знаний по конфигурации 1С и BSL.

Рассчитан на использование любой LLM без контекста проекта: инструкции
протокола и описания инструментов содержат справочник по базе данных,
глоссарий 1С и рекомендуемые рабочие процессы.

Транспорты:
- stdio (по умолчанию): JSON-RPC 2.0, сообщения по одному на строку stdin/stdout;
  запуск, в т.ч. через SSH со стороны MCP-клиента:
    1confdb-knw <путь-к-базе.sqlite>
    python -m confdb.mcp_server <путь-к-базе.sqlite>
- HTTP (опция --port): сервер слушает порт, клиент подключается по URL
  (Streamable HTTP: POST /mcp; legacy SSE: GET /sse + POST /messages).
  Для доступа с другой машины — SSH-туннель:
    ssh -L 8765:127.0.0.1:8765 user@host
  и в конфиге клиента {"url": "http://127.0.0.1:8765/mcp"}.

Путь к базе можно не указывать — тогда берётся last_db из
~/.confdb/config.json, а при его отсутствии база ищется сама:
*.db/*.sqlite в текущем каталоге, db/ и _out/ (и в корне установки,
если запуск из venv). Свежая установка с привезённой базой работает
без ручной правки конфига.

Баз можно открыть несколько одновременно (например, основная
конфигурация + расширения/обработки): перечислите несколько путей
при запуске либо открывайте базы инструментом db_open уже на ходу;
активная база переключается инструментом db_use.
"""
import argparse
import bisect
import collections
import functools
import glob
import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import compare
from . import llm_log
from . import header_props
from .config import load_config
from .db.writer import FTS_TABLE, SCHEMA_VERSION, TYPE_RU, enum_value_count, \
    fts_index_info, fts_shard_paths, tabular_field_counts

PROTOCOL_VERSION = '2024-11-05'

# пути объектов наружу — «как в конфигураторе»: Справочник.Имя[.Подобъект];
# на вход принимается и старый слэш-формат Catalog/Имя
_RU2TYPES = {}
for _stem, _ru in TYPE_RU.items():
    _RU2TYPES.setdefault(_ru, []).append(_stem)
    _RU2TYPES.setdefault(_ru.replace(' ', ''), []).append(_stem)
# Русское имя типа принимается в любом регистре и без пробелов: сервер печатает
# 'Регистр накопления.Имя', а язык запросов и BSL пишут 'РегистрНакопления.Имя'
# — это один и тот же тип.
_RU2TYPES_LOW = {}
for _key, _stems in _RU2TYPES.items():
    for _stem in _stems:
        if _stem not in _RU2TYPES_LOW.setdefault(_key.lower(), []):
            _RU2TYPES_LOW[_key.lower()].append(_stem)
_TYPE_SLASH_RE = re.compile(
    '(?:' + '|'.join(map(re.escape, sorted(TYPE_RU, key=len, reverse=True))) + ')/')
# 'Справочник.Имя' в строковых литералах sql -> внутренний 'Catalog/Имя'
_RU_PATH_LIT_RE = re.compile(
    "'(" + '|'.join(map(re.escape, sorted(_RU2TYPES, key=len, reverse=True))) +
    r")\.([^'.]+)'", re.IGNORECASE)


def _type_stems(name):
    """Англ. stem'ы типа метаданных по его русскому имени (регистр не важен)."""
    return _RU2TYPES_LOW.get((name or '').strip().lower())


def _sql_rewrite(query):
    def sub(match):
        stems = _type_stems(match.group(1))
        return f"'{stems[0]}/{match.group(2)}'" if stems else match.group(0)
    return _RU_PATH_LIT_RE.sub(sub, query)


def ru_path(path):
    """'Catalog/Х/CatalogForm/У' -> 'Справочник.Х.У'."""
    parts = str(path).split('/')
    if len(parts) % 2 or parts[0] not in TYPE_RU:
        return str(path)
    return '.'.join([TYPE_RU[parts[0]]] + parts[1::2])


_REGISTER_TYPES = frozenset({
    'InformationRegister', 'AccumulationRegister',
    'AccountingRegister', 'CalculationRegister',
})

_PERIODICITY = header_props.PERIODICITY


def _register_card_info(obj_type, header_json):
    """Свойства регистра из header_json: периодичность, режим записи."""
    return header_props.register_props(obj_type, header_json)


def _build_event_index(conn):
    """Подписки на события одной базы: by_path, by_source, by_handler.

    Ключ by_handler — (путь общего модуля, имя метода в нижнем регистре): по
    нему get_method отвечает, что метод вызывается ещё и подпиской, которую
    лексический анализ кода не видит.
    """
    q = conn.execute
    index = {'by_path': {}, 'by_source': {}, 'by_handler': {}}
    if not q("SELECT 1 FROM meta_object WHERE type='EventSubscription'"
             ' LIMIT 1').fetchone():
        return index
    refs, by_uuid, all_paths = {}, {}, set()
    for path, uuid, header in q('SELECT path, uuid, header_json FROM meta_object'):
        all_paths.add(path)
        if uuid:
            by_uuid.setdefault(uuid, path)
        ref = header_props.self_ref_uuid(header)
        if ref:
            refs.setdefault(ref, path)
    for path, header in q("SELECT path, header_json FROM meta_object"
                          " WHERE type='EventSubscription' ORDER BY ord, path"):
        props = header_props.event_subscription('EventSubscription', header)
        if not props:
            continue
        if 'source_paths' in props:
            # база из выгрузки: источники — готовые пути, обработчик — имя
            # общего модуля (uuid в XML-заголовке нет)
            declared = props['source_paths']
            sources = [p for p in declared if p in all_paths]
            handler = ('CommonModule/' + props['handler_module']) \
                if props.get('handler_module') else None
            if handler is not None and handler not in all_paths:
                handler = None
            entry = dict(props, path=path, sources=sources, handler=handler,
                         unresolved=props.get('unresolved_sources', 0)
                         + len(declared) - len(sources))
        else:
            sources = [refs[u] for u in props['sources'] if u in refs]
            entry = dict(props, path=path, sources=sources,
                         handler=by_uuid.get(props['handler_uuid'] or ''),
                         unresolved=len(props['sources']) - len(sources))
        index['by_path'][path] = entry
        for src in sources:
            index['by_source'].setdefault(src, []).append(entry)
        if entry['handler'] and entry['handler_method']:
            key = (entry['handler'], entry['handler_method'].lower())
            index['by_handler'].setdefault(key, []).append(entry)
    return index


def _handler_name(entry):
    """«Общий модуль.Имя.Метод» — обработчик подписки, или почему его нет."""
    if entry['handler'] and entry['handler_method']:
        return f'{ru_path(entry["handler"])}.{entry["handler_method"]}'
    if entry['handler']:
        return f'{ru_path(entry["handler"])} (имя метода не извлечено)'
    return 'общий модуль не найден в базе'


def _subscription_lines(entry, method_found=True, limit=0, offset=0, source=None):
    """Строки подписки для паспорта: событие, обработчик, источники.

    source — фильтр по объекту-источнику (подстрока пути): прямо отвечает,
    входит ли конкретный объект в подписку. limit/offset — пагинация полного
    списка источников (отзыв LLM 2026-11-30: список обрезался «8 из 90» без
    возможности дочитать). Без limit — компактные первые 8 для паспорта.
    """
    handler = _handler_name(entry)
    if entry['handler'] and entry['handler_method'] and not method_found:
        # подписка объявлена, а метода в модуле нет: правило не работает,
        # и это важнее, чем его отсутствие в списке вызовов
        handler += ' (метод не найден в модуле)'
    sources = entry['sources']
    total = len(sources) + entry['unresolved']
    head = [f'Событие: {entry["event"]}', f'Обработчик: {handler}']
    if source:
        sf = str(source).lower()
        matched = [s for s in sources
                   if sf in s.lower() or sf in ru_path(s).lower()]
        if matched:
            body = (f'Источники по фильтру «{source}» ({len(matched)} из {total}): '
                    + ', '.join(ru_path(s) for s in matched))
        else:
            body = (f'«{source}» в подписку НЕ входит (среди {len(sources)} '
                    f'распознанных источников из {total})')
        if entry['unresolved']:
            body += (f'; {entry["unresolved"]} из {total} не распознано '
                     f'(фильтр по ним невозможен)')
        return head + [body]
    if limit > 0:
        shown = sources[offset:offset + limit]
        text = ', '.join(ru_path(s) for s in shown) or 'нет на этой странице'
        body = f'Источники ({total}), страница offset={offset} ({len(shown)}): ' + text
        if offset + limit < len(sources):
            body += f'; следующая страница offset={offset + limit}'
        if entry['unresolved']:
            body += f'; {entry["unresolved"]} из {total} не распознано'
        return head + [body]
    shown = sources[:8]
    text = ', '.join(ru_path(s) for s in shown)
    if len(sources) > len(shown):
        text += f', … ещё {len(sources) - len(shown)} (limit/offset — весь список)'
    if entry['unresolved']:
        text = ((text + '; ') if text else '') + \
            f'{entry["unresolved"]} из {total} не распознано'
    return head + [f'Источники ({total}): ' + (text or 'не указаны')]


def _source_subscriptions_line(entries):
    """Строка «Подписки на события» в паспорте объекта-источника."""
    parts = [f'{e["event"]} → {_handler_name(e)}' for e in entries[:6]]
    if len(entries) > 6:
        parts.append(f'… ещё {len(entries) - 6}')
    return 'Подписки на события: ' + '; '.join(parts)


def _method_subscriptions_line(entries, limit=6):
    """Строка «вызывается подписками на события» в ответе get_method."""
    parts = [f'{e["event"]} — {ru_path(e["path"])} '
             f'(источников: {len(e["sources"]) + e["unresolved"]})'
             for e in entries[:limit]]
    if len(entries) > limit:
        parts.append(f'… ещё {len(entries) - limit}')
    return 'вызывается подписками на события: ' + '; '.join(parts)


def _exchange_plan_lines_named(names, q):
    """Состав плана обмена из базы-выгрузки: строки «Класс.Имя» → пути."""
    from .header_props import CLASS_ALIAS_NAMES
    total = len(names)
    groups = {}
    missing = 0
    cache = {}
    for name in names:
        cls, _, obj = name.partition('.')
        cls = CLASS_ALIAS_NAMES.get(cls, cls)
        key = (cls, obj)
        if key not in cache:
            cache[key] = q('SELECT type, path FROM meta_object'
                           ' WHERE type=? AND name=? LIMIT 1',
                           (cls, obj)).fetchone()
        hit = cache[key]
        if hit is None:
            missing += 1
        else:
            groups.setdefault(hit[0], []).append(hit[1])
    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    if total <= 12:
        text = ', '.join(ru_path(p) for _, paths in ordered for p in paths)
    else:
        text = ', '.join(f'{TYPE_RU.get(t, t)} {len(paths)}'
                         for t, paths in ordered)
    if missing:
        text = ((text + '; ') if text else '') + \
            f'{missing} из {total} не найдено в базе'
    return [f'Состав плана обмена ({total}): ' + (text or 'пуст')]


def _exchange_plan_lines(uuids, known):
    """Строка состава плана обмена: какие объекты он синхронизирует."""
    total = len(uuids)
    groups = {}
    missing = 0
    for u in uuids:
        hit = known.get(u)
        if hit is None:
            missing += 1
        else:
            groups.setdefault(hit[1], []).append(hit[0])
    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    if total <= 12:
        text = ', '.join(ru_path(p) for _, paths in ordered for p in paths)
    else:
        # состав бывает на тысячи объектов (у плана ОбновлениеИнформационнойБазы
        # УНФ их 1889): перечень имён утопил бы паспорт, поэтому крупные планы
        # показываются разбивкой по типам
        text = ', '.join(f'{TYPE_RU.get(t, t)} {len(paths)}'
                         for t, paths in ordered)
    if missing:
        text = ((text + '; ') if text else '') + \
            f'{missing} из {total} не найдено в базе'
    return [f'Состав плана обмена ({total}): ' + (text or 'пуст')]


def _predefined_lines(q, oid, rows, obj_type, limit=60):
    """Дерево предопределённых элементов с видами субконто счёта.

    rows — (ord, parent_ord, name, code, display) в порядке обхода в глубину.
    Корневой узел («Счета», «Элементы») элементом не является: в паспорт он не
    печатается, но остаётся в таблице строкой с parent_ord IS NULL.
    """
    subconto = {}
    for owner, kind, flags in q(
            "SELECT p.ord, COALESCE(NULLIF(k.display, ''), k.name, s.uuid), s.flags"
            ' FROM predefined_subconto s'
            ' JOIN predefined p ON p.id = s.predefined_id'
            ' LEFT JOIN predefined k ON k.id = s.kind_id'
            ' WHERE p.object_id = ? ORDER BY s.predefined_id, s.ord', (oid,)):
        subconto.setdefault(owner, []).append(kind + (f' [{flags}]' if flags else ''))
    children = {}
    for ord_no, parent, name, code, display in rows:
        children.setdefault(parent, []).append((ord_no, name, code, display))
    total = sum(1 for row in rows if row[1] is not None)
    noun = 'счета' if obj_type == 'ChartOfAccounts' else 'элементы'
    lines = [f'Предопределённые {noun} ({total}):']
    shown = 0

    def walk(parent, depth):
        nonlocal shown
        for ord_no, name, code, display in children.get(parent, []):
            if shown >= limit:
                return
            code = (code or '').strip()
            label = name if not display or display == name else f'{name} — {display}'
            lines.append('  ' * (depth + 1) + (f'{code} {label}' if code else label))
            kinds = subconto.get(ord_no)
            if kinds:
                lines.append('  ' * (depth + 2) + 'субконто: ' + '; '.join(kinds))
            shown += 1
            walk(ord_no, depth + 1)

    for row in rows:
        if row[1] is None:
            walk(row[0], 0)
    if total > shown:
        lines.append(f'  … и ещё {total - shown} (таблица predefined)')
    return lines


def ru_text(text):
    """Внутренние слэш-пути 'Catalog/Х' -> 'Справочник.Х' в произвольном тексте.

    Применяется и к сообщениям валидатора запросов: наружу всё отдаётся в форме
    «как в конфигураторе», внутренний формат пути не должен попадать в ответ.
    """
    if not text:
        return text
    return _TYPE_SLASH_RE.sub(lambda m: TYPE_RU[m.group(0)[:-1]] + '.', text)


def ru_type_str(text):
    """'Ссылка: Catalog/Валюты' -> 'Ссылка: Справочник.Валюты'.

    Голая 'Ссылка' — обобщённый тип платформы (ЛюбаяСсылка, Характеристика):
    его uuid не соответствует ни одному объекту конфигурации, поэтому подпись
    говорит о неконкретизированном типе, а не о ненайденной цели. Отдельный
    случай «цель известна по имени, но объекта в базе нет» writer помечает сам.
    """
    if not text:
        return text
    text = ru_text(text)
    parts = [p.strip() for p in text.split(' | ')]
    annotated = []
    for part in parts:
        if part == 'Ссылка':
            annotated.append('Ссылка (тип не конкретизирован)')
        else:
            annotated.append(part)
    return ' | '.join(annotated)


def _bsl_regions(body):
    """Области комментариев и строковых литералов BSL: [(start, end, kind)].

    Быстрый один проход для фильтра поиска по телам (scope): // комментарии,
    строки в двойных кавычках ("" — экранирование, перенос через | в начале
    следующей строки), даты в одинарных. kind: 'comment' | 'string'; всё
    остальное — исполняемый код. Не полный лексер: для фильтрации совпадений
    достаточно областей, а не токенов.
    """
    regions = []
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c == '/' and body.startswith('//', i):
            j = body.find('\n', i + 2)
            j = n if j < 0 else j
            regions.append((i, j, 'comment'))
            i = j
        elif c == '"' or c == "'":
            quote = c
            j = i + 1
            while j < n:
                ch = body[j]
                if quote == '"' and ch == '"':
                    if body.startswith('""', j):
                        j += 2
                        continue
                    j += 1
                    break
                if ch == '\n':
                    if quote == '"':
                        k = j + 1
                        while k < n and body[k] in ' \t\r':
                            k += 1
                        if k < n and body[k] == '|':
                            j = k + 1
                            continue
                    break
                j += 1
            regions.append((i, min(j, n), 'string'))
            i = min(j, n)
        else:
            i += 1
    return regions


def _scope_kind_at(regions, starts, pos):
    """Область позиции: 'comment' | 'string' | 'code'."""
    k = bisect.bisect_right(starts, pos) - 1
    if k >= 0 and pos < regions[k][1]:
        return regions[k][2]
    return 'code'


def _scope_accepts(kind, scope):
    if scope == 'code':
        return kind == 'code'
    if scope == 'strings':
        return kind == 'string'
    if scope == 'no_comments':
        return kind != 'comment'
    return True  # all


def body_has_scope(body, needle, scope):
    """body_has с областью поиска: all / code / strings / no_comments.

    SQL-функция для find_methods(scope=…): совпадение засчитывается, только
    если игла встречается в исполняемом коде (code), в строковых литералах
    (strings) или вне комментариев (no_comments). Комментарии // и строки
    размечаются одним проходом (_bsl_regions), позиции вхождений ищутся
    быстрым find — полный лексер на каждое тело был бы слишком дорог.
    """
    if not isinstance(body, str) or not isinstance(needle, str):
        return False
    low_needle = needle.lower()
    if not low_needle:
        return False
    low_body = body.lower()
    if scope == 'all':
        return low_needle in low_body
    positions = []
    start = 0
    while len(positions) < 64:
        p = low_body.find(low_needle, start)
        if p < 0:
            break
        positions.append(p)
        start = p + 1
    if not positions:
        return False
    regions = _bsl_regions(body)
    starts = [r[0] for r in regions]
    for p in positions:
        if _scope_accepts(_scope_kind_at(regions, starts, p), scope):
            return True
    return False


def body_hits(body, needle, line_start=1, limit=3, width=150, scope='all'):
    """Строки тела метода, содержащие подстроку: ['строка N: <текст>', …].

    Номер строки — в модуле, а не в теле (line_start метода уже учтён), поэтому
    по нему работают get_method и find_method_context. Сравнение без учёта
    регистра: LIKE в SQLite сворачивает регистр только для ASCII, а имена 1С
    кириллические, поэтому здесь сворачиваем сами. scope ограничивает область
    совпадений (code/strings/no_comments) — как в body_has_scope.
    """
    low = needle.lower()
    regions = _bsl_regions(body) if scope != 'all' else None
    starts = [r[0] for r in regions] if regions is not None else None
    hits = []
    offset = 0
    for i, line in enumerate(body.split('\n')):
        ll = line.lower()
        if low in ll:
            ok = True
            if scope != 'all':
                ok = False
                s = 0
                while True:
                    p = ll.find(low, s)
                    if p < 0:
                        break
                    kind = _scope_kind_at(regions, starts, offset + p)
                    if _scope_accepts(kind, scope):
                        ok = True
                        break
                    s = p + 1
            if ok:
                hits.append(f'строка {line_start + i}: {line.strip()[:width]}')
                if len(hits) >= limit:
                    break
        offset += len(line) + 1
    return hits


MAX_PAGE_LIMIT = 200    # потолок страницы поисковых инструментов (как LIMIT у sql)
COUNT_CACHE_MAX = 128   # сколько итогов COUNT(*) помнить на одну базу


class UserError(ValueError):
    """Ошибка запроса пользователя: неверный алиас, пустая группа, не-SELECT.

    Отдельный класс, а не голый ValueError: внутренняя ошибка (например,
    распаковка строки результата) не должна обозначаться как неверный запрос
    пользователя — голый ValueError диагностика считает INTERNAL.
    """


def page_limit(limit):
    """Размер страницы поиска: целое в границах 1..MAX_PAGE_LIMIT.

    Потолок общий для всех поисковых инструментов: раз выдачу можно листать
    параметром offset, раздувать limit незачем, а большой ответ съедает
    контекст вызывающей модели.
    """
    return max(1, min(int(limit), MAX_PAGE_LIMIT))


def page_offset(offset):
    """Сколько первых совпадений того же поиска пропустить: целое >= 0."""
    return max(0, int(offset))


def page_note(total, offset, shown, detail=''):
    """Хвост поискового ответа: total_count, диапазон и offset следующей порции.

    Модель обязана видеть, что список обрезан, и как взять продолжение: без
    этой строки «первые 20» выглядят как все найденные, и вместо листания
    страниц вызывающая сторона начинает уточнять маску наугад.
    """
    if not shown:
        if not total:
            return f'всего найдено 0{detail}'
        return (f'всего найдено {total}{detail}; offset={offset} за пределами '
                'списка — повторите с offset=0')
    first, last = offset + 1, offset + shown
    if last < total:
        return (f'всего найдено {total}{detail}; показано {first}–{last}; '
                f'есть ещё {total - last} — следующий вызов с offset={last}')
    return f'всего найдено {total}{detail}; показано {first}–{last}; это все результаты'


def _source_row(conn):
    """Сведения о сборке из строки `source`."""
    row = conn.execute(
        'SELECT file, created, root_uuid, file_sha256, file_size, extractor_version, skipped_objects'
        ' FROM source ORDER BY id LIMIT 1').fetchone()
    if not row:
        return {}
    return dict(zip(('file', 'created', 'root_uuid', 'file_sha256',
                     'file_size', 'extractor_version', 'skipped_objects'), row))


def sha_line(sha256, size=None):
    """'SHA-256 исходника: <отпечаток> (<размер> байт)' либо почему его нет."""
    if not sha256:
        return ('SHA-256 исходника: не сохранён (база собрана раньше, чем '
                'появился отпечаток; пересобрать — confdb extract --force)')
    tail = f' ({size} байт)' if size else ''
    return f'SHA-256 исходника: {sha256}{tail}'


def _db_meta(server, db=None):
    """Метаданные текущей базы для JSON-конверта: ревизия, исходник, алиас."""
    alias = server._alias(db)
    info = server.dbs[alias]
    conn = info['conn']
    schema_rev = info.get('schema', 0)
    src = _source_row(conn)
    # группа, в которой состоит база (если несколько — первая)
    group = None
    for gname, aliases in server.groups.items():
        if alias in aliases:
            group = gname
            break
    return {
        'alias': alias,
        'path': info['path'],
        'group': group,
        'schema_revision': schema_rev,
        'extractor_version': src.get('extractor_version'),
        'source': {
            'file_sha256': src.get('file_sha256') or '',
            'extracted_at': src.get('created'),
            'skipped_objects': src.get('skipped_objects', 0),
        },
    }


def _json_envelope(tool_name, meta, data, status='ok',
                   completeness=None, limits=None):
    """Единый конверт JSON-ответа инструмента прав ролей."""
    return {
        'tool': tool_name,
        'db': {
            'alias': meta['alias'],
            'path': meta['path'],
            'group': meta['group'],
        },
        'schema_revision': meta['schema_revision'],
        'extractor_version': meta['extractor_version'],
        'source': meta['source'],
        'status': status,
        'completeness': completeness or {},
        'limits': limits or [],
        'data': data,
    }


PRIMER = """1confdb-knw: MCP server over one or several knowledge bases of a 1C:Enterprise 8 configuration — metadata, BSL code and SKD queries, extracted from binary .cf/.cfe/.epf files into SQLite. 1C is a Russian business-automation platform; a configuration contains metadata objects, their fields, modules of 1C-language code (Russian keywords) and SKD report queries. All object/field names are in Russian.

GLOSSARY: Catalog=справочник (directory), Document=документ, InformationRegister/AccumulationRegister=регистры, Enum=перечисление, DataProcessor=обработка, Report=отчет, DefinedType=определяемый тип, CommonAttribute=общий реквизит, CommonModule=общий модуль. Tabular section (табличная часть) = row table of an object (e.g. Документ.ЗаказПокупателя has section Запасы with fields Номенклатура, Цена…).

OBJECT PATHS: tools return and accept configurator-style Russian dotted paths: 'Справочник.Номенклатура', nested 'Справочник.Х.ФормаЭлемента' (legacy 'Catalog/Х/…' slash form is also accepted as input). In the 1C query language the table name for an object is exactly this dotted form: 'Справочник.Имя', 'Документ.Имя', 'РегистрСведений.Имя'…

Управляемые формы. form_bsl(path, limit, offset) показывает макет как процедуру BSL. full=true сохраняет данные для сборки в bsl-trans-form, если база содержит Form.xml (выгрузка XML или extract --full-forms). Из одного elem.json доступно только частичное описание. Тела обработчиков читайте через module_outline и get_method.

COMMON MODULES: in BSL code a common module is called by its bare name: 'ИмяМодуля.Функция(...)'. Prefixes like 'ОбщийМодуль.', 'Общий модуль.', 'ОбщМодуль.' are NOT valid code — never write them. The dotted 'Общий модуль.Имя' form only identifies the object in this knowledge base.

DATABASE FILE: the SQLite file is internal to the server. Do NOT search for it, open it, read it from disk, or ask the user for its location — you have no filesystem access to it. Everything is available through the tools below; the sql tool runs arbitrary read-only SELECTs.

PLATFORM SYNTAX HELPER: when the server runs with --syntax-db, three extra tools answer from the 1C platform's BUILT-IN SYNTAX HELPER — documentation of the standard library itself, independent of any configuration: syntax_search (fuzzy search over ~25300 topics: global-context methods, types and their members, system-table fields; RU/EN names, word parts and typos all work), syntax_card(id) (the full card: RU/EN signatures, parameters with types, availability per platform — server/thick/thin/web/mobile, since-version, description, example, cross-links), syntax_children(id) (tree navigation; no id = the two roots). Use them to verify that a global method exists and to get its exact signature, parameters and execution contexts BEFORE writing code; ids marked '(id=N)' inside card texts are syntax_card targets. The division of labor: configuration bases tell what THIS configuration contains, the syntax helper tells what the PLATFORM offers. db_list reports the helper's status up front (attached: platform version and topic count; not attached: how to attach it) — read it there BEFORE the first syntax_* call. If the helper is not attached, the tools say so — a server setup fact, not a query error; do not retry: tell the user the server must be started with --syntax-db <path to syntax.db> (or the syntax_db key in ~/.confdb/config.json, then restarted); syntax.db is built from the platform's help file: 'confdb hbk unpack <shcntx_ru.hbk from the platform bin directory> -o <dir>' then 'confdb hbk build <dir> --db syntax.db'.

MULTIPLE DATABASES: the server can hold several knowledge bases at once — typically the MAIN configuration plus extensions/data processors (.cfe/.epf extracted into their own .db files). Each open base has an alias. All tools query the ACTIVE base; to query a specific base without switching, pass its alias as the db parameter (e.g. find_objects(mask=…, db='расш_интеграция')). Management tools: db_list (what is open, which is active), db_open (open another base file while the server runs — the path comes from the user), db_use (switch the active base), db_close. An extension usually adds/overrides objects of the main configuration — if something is not found in one base, check the other. Special db value '*': run a tool on every open base at once (the answer is sectioned per base) — one call to compare the main configuration with all extensions.

CONFIGURATION GROUPS: a group bundles related databases (main configuration + extensions + data processors) as a single unit. SEVERAL groups can be open at the same time — typically two different configurations, or two releases of the same one; group_list shows them all and marks the active one. To query ONE group separately, pass group=<name> to any data tool: it runs on every database of that group and sections the answer per database. group='*' runs the tool on every group at once, keeping the groups apart in the answer. WITHOUT the group parameter only the ACTIVE base is queried — NOT the whole active group — so when several groups are open always name the group you mean; db='*' ignores the division and mixes every open base, so prefer group='*' for a per-group picture. Priority: explicit group > explicit db > the active base. group_use switches the active group and makes its first base the active one. Management tools: group_create (create an empty group), group_add_db (add an open database to a group), group_remove_db (remove a database from a group — the database itself stays open), group_list (all groups with their databases), group_use (switch the active group), group_close (delete a group — databases are NOT closed). compare_object and extension_diff take explicit aliases (db_left/db_right, extension_db/base_db) and know nothing about groups — pick the aliases with db_list/group_list.
EXPLICIT TARGET RULE: when MORE THAN ONE base OR more than one group is open, ALWAYS name the target explicitly in every data tool — db=<alias> for one base, group=<name> for one group, db='*' / group='*' for all of them. Do NOT rely on the active base: it is only a convenience default for a SINGLE configuration (within a group the active base is the main .cf configuration, not an extension) and it never covers the other open bases or groups. db_list / group_list show what is open — when several are open, read the alias/group from there and pass it. Only when exactly one base is open may you omit db/group.
A base that cannot answer does NOT sink a fan-out call (group=<name>, group='*', db='*'): its own section carries 'ошибка [КАТЕГОРИЯ]: …' — DB_LOCKED is transient, the same call may pass on a retry — while the other bases answer normally, and the answer ends with 'баз с ошибкой N из M: <aliases>' so a partial answer is never read as a complete one. The call is marked isError only when EVERY base refused; then the per-base sections are still there to show what broke where.

DATABASE IDENTIFIER: get_method(body_only=true) returns just the stored source for one database. The regular database reports include a header line identifying the source database and, when the base belongs to a group, the group: '=== группа <имя> / база <алиас> (<путь>) ===' (a base in several groups prints all of them: '=== группы A, B / база …'). Read it before trusting a result: it says which configuration the answer came from. This lets you compare configurations (e.g. standard vs customized) or understand which base contains a method (main configuration vs extension). Use db='*' to query all bases at once and compare results side-by-side.

PAGING SEARCH RESULTS: find_objects, find_field, find_methods, find_skd, find_xdto, refs_of, role_rights and object_rights return ONE PAGE of their hits — limit is the page size (1..200), offset is how many hits of the SAME search to skip. Every answer ends with a paging line: '… всего найдено N; показано a–b; есть ещё K — следующий вызов с offset=b' (total hit count, the range shown, how many are left and the offset to pass for the next page); when the page holds everything it says 'это все результаты' instead. The order of hits is stable, so consecutive pages never overlap or skip — to read further, call the same tool with the printed offset. Do NOT raise limit to 200 and do not narrow the mask just to fit one answer: page. find_xdto counts matching types and properties as one list (types first, then properties) and names both counts; refs_of pages each of its two lists with the same offset; role_rights pages the targets of a role and object_rights pages the roles touching an object.

COMPARING BASES: config_diff(db_left, db_right, mode="detailed") lists added, removed, changed and renamed objects across two releases. Page with limit/offset and use format="json" to automate the audit. Set expect={alias: source SHA-256 or prefix} to pin the input files. Use the returned paths in compare_object to see changed fields, forms, code and SKD. Use method_diff to inspect a signature and body, including parameter passing mode. extension_diff(extension_db, base_db, base_db_new) reports target availability per release, changed target declarations, changed borrowed objects and affected direct call sites. configuration_info and db_list identify the source kind and release. The comparison tools take explicit aliases for the input bases.

REGISTERS: object_card of a РегистрСведений/РегистрНакопления lists Измерения (dimensions — they form the record key), Ресурсы (resources — the stored values) and Реквизиты (attributes) as SEPARATE groups, plus Периодичность and Режим записи (независимый / подчинение регистратору). Before writing СрезПоследних or joining a register, check whether the field you rely on is a dimension: only dimensions guarantee one row per key. A periodicity code that could not be decoded is shown as the raw code, never as a guessed name.

ROLE RIGHTS: role_rights(role) lists the EXPLICIT rights one role carries — a line per target (the object itself, one of its attributes / tabular-section fields, or one of its tabular sections) with the rights set on it and the record-level restriction (RLS) text; object_rights(path) turns it around and lists the roles that carry explicit rights on that object, its fields and sections included (pass role to see one role-object pair in full). Storage is SPARSE: a target or a role absent from the answer means the right is NOT SET, never 'denied' — and roles whose rights file could not be read are counted out loud instead of being silently missing. THREE UUID SPACES — never merge them into one dictionary: (1) right_uuid is the PLATFORM RIGHT KIND (one of 66 across the entire 1C platform, e.g. '287b74b8…' = 'Чтение' — but the name is NOT confirmed, only the uuid; printed as 'право 287b74b8=1'); (2) target_uuid is the TARGET OBJECT in this configuration (the object/attribute/tabular section the right applies to; printed as a Russian path like 'Справочник.Номенклатура' or 'цель uuid …' when unresolved); (3) role uuid (role_id in role_right) is the ROLE ITSELF as a metadata object (the row in meta_object where type='Role'). The configuration holds NO right names and no value dictionary, so never render them as 'Чтение'/'Запись' or as allowed/forbidden — say that the name is not confirmed. FIVE STATES of a right record — never collapse them: (1) extracted and interpreted — a row in role_right with a resolved target and a known value; (2) extracted partially — the file was read, but the target uuid did not resolve (shown as 'цель не распознана' with a reason: marker de29c81d / dedup fields / subitem without table); (3) data present but meaning unconfirmed — right uuid and value stored, but the platform dictionary of 66 right kinds is NOT filled, so names shown as uuid with caveat; (4) data unavailable — parsed=0 in role_rights_state, file could not be read (error in role_rights_state.error); (5) no explicit record — sparse storage, absence means NOT SET. NEVER conclude 'access denied' from absence: the role may carry the right on a different target, or inherit from another role, or the file may be unreadable. LONG TEXTS: RLS texts are truncated to 600 chars by default; pass full=True to role_rights/object_rights to get full RLS texts and (for object_rights) lift the 12-targets-per-role cap — the short answer names how many are truncated/hidden and says 'передайте full=True для полного текста'.

EFFECTIVE RIGHTS: effective_rights(roles=[…], path=?) combines EXPLICIT rights of several roles — one row per (target, right) with the list of source roles. Storage is SPARSE: absence of a record means the right is NOT SET for all listed roles, never 'denied'. Roles with parsed=0 (unreadable rights file) are counted as incomplete input; the answer always says 'вывод неполон: возможны динамические проверки (ПривилегированныйРежим, ПравоДоступа)' — privileged mode, programmatic access checks and UI visibility are beyond static analysis. role_diff(roles_a, roles_b) shows which (target, right) pairs exist only in set A, only in set B, or in both — useful for 'what will be lost if I narrow the role?' or 'what does this extension role add?'. Neither tool implements role inheritance: 1C has no role inheritance mechanism, so the union is purely set-theoretic over explicit records.

JSON FORMAT: tools role_rights, object_rights, effective_rights accept parameter format='text'|'json' (default 'text'). With format='json' they return a structured envelope: {tool, db: {alias, path, group}, schema_revision, extractor_version, source: {file_sha256, extracted_at}, status: 'ok'|'incomplete'|'error', completeness: {total, shown, ...}, limits: [...], data: {...}}. The envelope carries the source fingerprint (SHA-256) and extraction date for reproducibility — you can verify the answer was built from the same .cf file. Status 'incomplete' means some roles were unreadable (parsed=0) or targets unresolved; 'error' means the role/object was not found. Other tools still return text only — JSON format will be extended gradually if needed.

DATABASE SCHEMA (for the sql tool; path columns store the legacy slash form 'Catalog/Имя', but string literals in the Russian dotted form ('Справочник.Имя') are auto-converted — either form works in WHERE path = …):
- meta_object(id, path, type, type_ru, name, uuid, comment, parent_id, ord). path like 'Catalog/Номенклатура'; type = English stem (Catalog, Document, InformationRegister, Enum, CommonModule, DefinedType…); type_ru = Russian label as in the configurator.
- meta_attribute(object_id, ord, name, type_str, tabular, uuid). Object fields; tabular NULL = header attribute, else the tabular section the field belongs to; uuid = the field's own metadata id (what a role right on a field points at), NULL when the header carries none. type_str examples: 'Строка(50)', 'Число', 'Ссылка: Справочник.Валюты', 'ОпределяемыйТип: … (Ссылка: …)', composites joined with ' | '. Read the unresolved forms as follows: 'Ссылка' alone = a generic platform type (any reference), NOT an extraction failure; 'Ссылка: Имя (объект не найден в базе)' = the target name is known but no such object exists in THIS base — check the other open bases; type_str NULL = the metadata header carries no type description for this field, i.e. not extracted.
- meta_tabular(object_id, ord, name, uuid) — tabular sections in declaration order; uuid = the section's own metadata id.
- module(object_id, code_name, context, body). code_name: 'obj' (object module), 'mgr' (manager module), form/common modules etc.; context = execution context for common modules (Сервер/Клиент/…); body = module text WITHOUT method bodies (signatures, comments, #Если regions) — a table of contents.
- method(id, module_id, ord, kind, name, signature, is_export, directives, description, line_start, line_end, body). Procedures/functions of the 1C code; directives like '&НаСервере'/'&НаКлиенте'; description = comment block above the method.
- attribute_ref(attribute_id, ord, uuid, object_id) — which metadata objects a field's type references (one row per member; NULL object = a generic platform type, whose uuid matches no object of this configuration). Use for joins and impact analysis ('who references X').
- xdto_type(object_id, ord, name, kind, base, base_ns, facets, enum_values) — the types an XDTO package declares: kind is objectType, valueType (a simple/enumeration type) or typeDef (an anonymous type nested in a property); base/base_ns name the base type and the namespace it comes from; facets holds the remaining XML attributes as 'name=value; …' (maxLength, totalDigits, localName…); enum_values lists the allowed values of an enumeration type. xdto_property(type_id, object_id, ord, name, type, type_ns, lower_bound, upper_bound, nillable, form, extra, nested_type_id) — properties: lower_bound=1 = obligatory, upper_bound=-1 = a list, form = Attribute|Element, nested_type_id → an anonymous nested type, extra = the remaining attributes; type_id NULL = a property declared by the package itself, outside any type. xdto_import(object_id, ord, namespace) — the namespaces the package imports. Prefer xdto_of/find_xdto over querying these directly.
- skd_query(object_id, ord, query) — report queries in the 1C query language (Russian keywords ВЫБРАТЬ/ИЗ/ГДЕ/СОЕДИНЕНИЕ/ОБЪЕДИНИТЬ).
- Табличные макеты 1С — find_mxl, mxl_of. mxl_documents(id, object_id, source_format, schema_version, sha256, structure_sha256, height, column_count, document_json, original, error), mxl_areas(id, document_id, name, kind, begin_row, end_row, begin_col, end_col, column_set), mxl_parameters(id, document_id, name, kind, row_index, col_index, column_set), mxl_area_parameters(area_id, parameter_id), mxl_resources(id, document_id, sha256, data, ref), mxl_text(id, document_id, row_index, col_index, language, kind, text). Координаты с нуля. Поиск по словам через mxl_text_fts MATCH с rowid=mxl_text.id.
- enum_value(object_id, ord, name, synonym) — enum values: name is the identifier (what Строка(Перечисление.Х.Значение) returns), synonym is the human-readable display string (NULL when absent/equal); an Enum with no rows here has no declared values. predefined(object_id, ord, parent_ord, uuid, name, code, display) — predefined elements (catalog items, chart-of-accounts accounts, characteristic-chart values) in depth-first order: parent_ord is the ord of the parent, and NULL only for the root node ('Счета'/'Элементы'), which is not an element; uuid identifies the element and is what a subconto kind points at; predefined_subconto(predefined_id, ord, uuid, kind_id, flags) — the subconto kinds of a predefined account: kind_id → the predefined element of the characteristic chart that names the kind, flags = 'Суммовой;Валютный;Количественный'; common_target(common_id, target_id) — objects a common attribute is attached to; subsystem_content — subsystem composition; source(file, created, root_type/root_name/root_uuid, file_size, file_sha256) — which .cf/.cfe/.epf the base was built from, when, and the SHA-256 of that file: equal digests identify the same source file; file.
- form_attribute(form_id, ord, name, type_str, main_attr, saved_data) — a form's attributes (form_id → the form's meta_object.id): name is directly usable in the form module; main_attr=1 marks the main attribute (the form's owner object, or a dynamic list for list forms). form_command(form_id, ord, name, action, modifies_data) — form commands, action = the handler method in the form module. form_event(form_id, ord, event, handler) — form event handlers (handler = a method of the form module; event may be NULL for cf bases). form_parameter(form_id, ord, name, type_str, key_param) — form parameters. These are the names to resolve when reading/writing form-module code; object_card of a form prints them.
- object_property(object_id, ord, name, value) — object link-properties: ScheduledJob name='MethodName' value='CommonModule.M.Method' (the handler the platform runs); FunctionalOption name='Location' / FunctionalOptionsParameter name='Use' (where the flag/parameter is stored); Constant/SessionParameter name='Type'; DocumentJournal name='RegisteredDocument' / Sequences name='Document' / Document name='RegisterRecord' — composition, one row per member (value = a path); Document.RegisterRecord = the registers a document posts to (which documents write to register X); CommonCommand name='CommandParameterType'; StyleItem name='Type'/'Value'; WSReference name='LocationURL'; HTTPService name='RootURL'; WebService name='Namespace'. object_card prints them.
- http_method(object_id, ord, url_template, http_method, handler) — an HTTP service's REST API map: one row per method of each URL template; url_template = the URL pattern, http_method = GET/POST/…, handler = the method in the service module that handles it. webservice_operation(object_id, ord, name, procedure_name, return_type, transactioned) — a web service's operations: procedure_name = the handler method, return_type = the local return type name. object_card of a service prints them.
- role_right(role_id, target_uuid, target_object_id, target_attr_id, target_tabular_id, sub_index, collection_uuid, target_flags, right_uuid, value, rls_text) — explicit role rights, SPARSE (no row = the right is not set); target_flags keeps the flags of the target record verbatim (their meaning is NOT confirmed — they only tell two targets sharing one uuid apart); role_rls_template(role_id, ord, name, text) — the role RLS templates; role_rights_state(role_id, version, parsed, targets, rights, rls_templates, error) — parsed=0 means the rights file could NOT be read (the reason is in error), which is not the same as a role without rights. Prefer role_rights / object_rights over querying these.
- source(file, created, root_type/root_name/root_uuid, file_size, file_sha256, extractor_version, skipped_objects) — which .cf/.cfe/.epf the base was built from, when, the SHA-256 of that file, and the extractor version (confdb.__version__); equal digests identify the same source file. skipped_objects counts objects skipped during extraction. extractor_version NULL = the base was built before revision 7 (2026-10-09).

1C QUERY LANGUAGE: Russian keywords, dotted paths, table names 'Справочник.Имя', 'Документ.Имя', 'РегистрСведений.Имя', 'РегистрНакопления.Имя.Обороты' (virtual tables: Остатки, Обороты, СрезПоследних…). Grouping clause is 'СГРУППИРОВАТЬ ПО' — the form 'СГРУППИРОВАНО' does NOT exist in the 1C query language. Example: ВЫБРАТЬ Т.Запасы.Номенклатура.Наименование ИЗ Документ.ЗаказПокупателя КАК Т ГДЕ Т.Сумма > 0.

RECOMMENDED WORKFLOW to write a query or 1C code: 1) configuration_info to know which configuration and release you are in, find_objects to locate objects; 2) object_card for its fields, sections, references and the event subscriptions fired on it (the platform calls those handlers, so there is no call site to find in code); 3) skd_of / find_skd to see how THIS configuration queries the same tables (best examples); 4) find_methods — by mask for a name/signature/description, or by text to search INSIDE method bodies: that is how you find EVERY place touching something (all writes to a register, all calls of a common module, all uses of a field) without falling back to a full-text sql query, and every hit carries its module line number; find_methods(text='"Имя"') finds all places where a string literal is mentioned (useful for dynamic calls); then find_method_context for a window around the call you need (it also gives stable insertion markers) and get_method for the full body — reuse existing code instead of inventing; 5) check_query to validate your query before use, and check_syntax to validate the SYNTAX of any BSL module code before you deliver it — pass text=<the code you wrote> (an empty result means the grammar is correct; it also checks an existing module by path+code_name); add semantic=True to resolve the code against THIS configuration (missing/non-export common-module methods, nonexistent metadata objects like Справочники.Х, queries embedded in the module, client-to-server common module calls, unused local variables, deprecated/insecure global calls) — a separate ERROR/WARNING/INFO section. Syntax checking is now BUILT IN (native parser, no Java / no separate 1confdb-knw-lsp variant); 6) method_dependencies before porting code to another configuration (it lists everything the code needs there — including dynamic calls via Вычислить/Выполнить with string literals, resolved against the configuration's modules and objects); when several releases or extensions are open at once, pass scope=[aliases] — the exact combination of bases where missing dependencies may be resolved — and expect={alias: sha256-prefix from configuration_info} to pin snapshots: a dependency found only OUTSIDE the scope is reported as such, never silently borrowed from another release; callers=True adds the INBOUND call graph (who calls this method — each edge names the module line, its enclosing conditions and how it was resolved; event subscriptions and extension interceptions appear as PLATFORM links: registration is not an execution fact, string dispatch stays unconfirmed), depth=2..3 expands the graph transitively, diff_db=<alias> marks every graph node with whether the method changed vs another base; compare_object / extension_diff to see how two configurations differ; 7) method_result_schema when a stock function returns a temporary table and you need its columns; 8) role_rights / object_rights for access analysis — what a role is given and which roles carry explicit rights on an object (its fields and tabular sections included); effective_rights(roles=[…]) to combine several roles and see which role carries each right; role_diff(roles_a, roles_b) to see what one set has that another lacks; role_impact(role) or role_impact(roles_before, roles_after) to assess what methods, SKD queries, and programmatic checks lose a right when a role is narrowed — shows layers (static rights, RLS, programmatic checks as heuristic, UI visibility out of scope) and names the boundary of static analysis (privileged mode, dynamic calls).

All tools are read-only. Prefer the dedicated tools over raw sql; use sql only for what is not covered. ANTI-LOOP: never issue more than two sql calls in a row — if sql did not answer the question, switch to the dedicated tools (find_objects, object_card, find_field, skd_of, refs_of). The schema is EXACTLY as documented above — never waste calls on PRAGMA / sqlite_master / schema guessing.

SCHEMA REVISION: every base is stamped with the schema revision it was built with (PRAGMA user_version) and the extractor version (source.extractor_version, revision 7+); this server answers only bases of its own revision — db_list and db_open print it, configuration_info shows both. A base of another revision is NOT read at all: every data tool answers 'база устарела: … --force' (or '… обновите 1confdb-knw' for a base built by a newer extractor). That is a fact about the file, not a fault of the query — do not retry with other tools or with sql, report the revision and the re-extract command to the user. Bases built before revision 7 (2026-10-09) have extractor_version NULL."""


def _group_items(groups):
    """Группы к открытию -> [(имя, [пути])]: словарь либо список пар."""
    if not groups:
        return []
    items = groups.items() if hasattr(groups, 'items') else groups
    result = []
    for item in items:
        name, paths = (item if isinstance(item, (tuple, list)) and len(item) == 2
                       else (None, None))
        if not name or not str(name).strip():
            raise UserError(f'имя группы не может быть пустым: {item!r}')
        if isinstance(paths, str):
            paths = [paths]
        result.append((str(name).strip(), list(paths or ())))
    return result


# -- права ролей ----------------------------------------------------------
# Право печатается первыми знаками его uuid: словаря «uuid -> русское имя права»
# в конфигурации нет (66 uuid прав не встречаются ни в одном .json дампа),
# поэтому выдуманного имени в выдаче быть не должно. Значение тоже идёт как
# записано в роли: его смысл платформенным словарём не подтверждён.
RIGHT_UUID_PREFIX = 8
RLS_TEXT_LIMIT = 600      # ограничение доступа длинное — страница не должна тонуть
TARGETS_PER_ROLE = 12     # сколько целей объекта печатать в строке роли
# специальный uuid, встречающийся в Configuration.json и заголовках форм — не объект
DE29_MARKER = 'de29c81d-d880-419b-8f65-cc49813f0e9a'

RIGHTS_NOTE = ('право = имя права из словаря RIGHT_NAMES (35 из 66 UUID распознаны),'
               ' для нераспознанных — первые 8 знаков UUID; значение — как в файле'
               ' роли (1 или -1), смысл значения платформенным словарём не подтверждён')


def _right_labels(rows):
    """'право Read=1; право Edit=-1' — из записей (uuid права, значение, RLS).

    Префикс 'право' отделяет uuid вида права (platform right, 66 штук) от uuid цели
    и uuid роли — три разных пространства, см. PRIMER ROLE RIGHTS.
    Если UUID есть в RIGHT_NAMES, показывается имя, иначе — первые 8 символов UUID.
    """
    from confdb.rights import RIGHT_NAMES
    parts = []
    for right, value, _rls in rows:
        name = RIGHT_NAMES.get(right.lower())
        if name:
            parts.append(f'право {name}={value}')
        else:
            parts.append(f'право {right[:RIGHT_UUID_PREFIX]}={value}')
    return '; '.join(parts)


def _target_label(obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                  sub_index, collection_uuid, flags=None):
    """Кем приходится цель права: объект, его реквизит/поле ТЧ или его ТЧ.

    Неразрешённый uuid печатается с префиксом 'цель uuid' — чтобы отличать от
    uuid права (вид права) и uuid роли (объект метаданных). Ни объектом, ни
    реквизитом, ни табличной частью этой базы он не является, а выдумывать
    сущность нельзя — смысл адресации «объект + отрицательный номер внутри
    коллекции» и у специального маркера `de29c81d-…` не подтверждён. `flags` —
    флаги записи цели из файла роли: они добавляются только когда без них две
    цели неотличимы, потому что их смысл тоже не подтверждён.
    """
    if attr_name:
        base = ru_path(obj_path)
        label = (f'{base}, поле {attr_tabular}.{attr_name}' if attr_tabular
                 else f'{base}, реквизит {attr_name}')
    elif tab_name:
        label = f'{ru_path(obj_path)}, табличная часть {tab_name}'
    elif obj_path:
        label = ru_path(obj_path)
    elif target_uuid and target_uuid.lower() == DE29_MARKER:
        label = ('специальный маркер платформы de29c81d (не объект метаданных;'
                 ' встречается в Configuration.json и заголовках форм)')
    elif sub_index is not None:
        label = (f'подобъект без распознанной таблицы (цель uuid {target_uuid};'
                 ' операция веб-сервиса / метод HTTP / подобъект обработки)')
    else:
        label = (f'цель не распознана (цель uuid {target_uuid};'
                 ' реквизит/ТЧ не извлечены, дедуп полей или подобъект)')
    if sub_index is not None:
        tail = f'подобъект №{sub_index}'
        if collection_uuid:
            tail += f' коллекции {collection_uuid[:RIGHT_UUID_PREFIX]}'
        label = f'{label} — {tail}'
    return f'{label} (флаги цели {flags})' if flags else label


def _rls_lines(rows, full=False):
    """Тексты ограничений доступа (RLS) из записей права — по строке на право.

    full=True — не обрезать длинные тексты (для инструмента с параметром full).
    """
    out = []
    for right, _value, rls in rows:
        if not rls:
            continue
        text = ' '.join(str(rls).split())
        if not full and len(text) > RLS_TEXT_LIMIT:
            text = text[:RLS_TEXT_LIMIT] + '… (обрезано)'
        out.append(f'    RLS для права {right[:RIGHT_UUID_PREFIX]}: {text}')
    return out


def _synchronized(fn):
    """Метод McpServer под общей блокировкой сервера.

    Инвариант «один вызов за раз» нужен не только HTTP-транспорту: соединения
    баз и шардов FTS общие на сервер, а поиск по телам ещё и пересоздаёт
    temp._fts_hits основного соединения. Точки входа (handle — stdio и HTTP,
    open_db/close_db/db_list — прямые вызовы TUI и CLI) берут одну и ту же
    RLock, поэтому вложенные вызовы того же потока не блокируются.
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


# Журнал запросов LLM (консоль лога): кольцевой буфер строк и предел длины
# ответа в записи — целиком ответы бывают очень большими (карточки, sql).
LLM_LOG_LINES = 400      # строк журнала держим в памяти
LLM_RESP_CHARS = 2000    # символов ответа на запись
LLM_RESP_LINES = 60      # строк ответа на запись

# разделы object_card (параметр sections): паспорт печатается всегда
CARD_SECTIONS = ('attrs', 'tabulars', 'enum', 'forms', 'props', 'api',
                 'predefined', 'subscriptions', 'modules', 'children',
                 'skd', 'xdto', 'refs')


class McpServer:
    """Обработчик JSON-RPC сообщений MCP поверх баз SQLite (read-only).

    Держит несколько баз одновременно (например, основная конфигурация
    плюс расширения/обработки): каждая видна под алиасом, инструменты
    работают с активной базой либо с явно указанной параметром db.
    """

    def __init__(self, db_paths=None, groups=None, syntax_db=None):
        self.dbs = {}      # алиас -> {'path':…, 'conn':…, 'ctx':…}
        self.active = None
        self.groups = {}   # имя_группы -> [алиас1, алиас2, ...]
        self.active_group = None
        self._config_comparison_cache = None
        self.syntax = None  # база синтакс-помощника: {'path','conn',…} или None
        # сериализация вызовов: см. _synchronized
        self._lock = threading.RLock()
        # журнал запросов LLM и ответов сервера (консоль лога TUI/веб);
        # llm_log_sink — необязательное эхо строк в консоль (stdio/HTTP standalone)
        self.llm_log = collections.deque(maxlen=LLM_LOG_LINES)
        self.llm_log_sink = None
        # запись журнала в отдельную базу SQLite (включается в UI/конфиге)
        self.llm_writer = None
        if isinstance(db_paths, str):
            db_paths = [db_paths]
        # Группы открываются первыми: активными становятся первая группа и её
        # первая база, а не «одиночная» база из db_paths (CLI --group, TUI).
        for name, paths in _group_items(groups):
            self.add_group_paths(name, paths)
        for path in db_paths or ():
            # активна первая указанная база, а не последняя
            self.open_db(path, activate=False)
        if syntax_db:
            self.attach_syntax_db(syntax_db)

    # -- журнал запросов LLM (консоль лога) ----------------------------------
    @_synchronized
    def configure_llm_log(self, enabled, path=None):
        """Включает/выключает запись журнала в отдельную базу SQLite.

        Вызывается из интерфейсов (переключатель) и при старте сервера из
        конфига. База журнала создаётся при включении; выключение закрывает
        соединение. Уже записанные вызовы остаются доступны для просмотра.
        """
        if not enabled:
            if self.llm_writer is not None:
                self.llm_writer.close()
                self.llm_writer = None
            return
        path = os.path.abspath(path or llm_log.DEFAULT_PATH)
        if self.llm_writer is not None and self.llm_writer.path == path:
            return
        if self.llm_writer is not None:
            self.llm_writer.close()
        self.llm_writer = llm_log.LlmLogWriter(path)

    def _log_llm_call(self, name, args, text, is_error=False, duration_ms=None):
        """Записывает запрос LLM и ответ сервера в журнал (консоль лога).

        Ответ обрезается до LLM_RESP_CHARS/LLM_RESP_LINES — целиком ответы
        бывают очень большими; полный текст всё равно уходит клиенту.
        Если включена запись в базу журнала (llm_writer), туда ответ
        сохраняется ПОЛНОСТЬЮ — для анализа поведения LLM.
        """
        try:
            argstr = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            argstr = str(args)
        if len(argstr) > 200:
            argstr = argstr[:200] + '…'
        mark = '✗' if is_error else '→'
        lines = [f'LLM {mark} {name} {argstr}']
        body = text if isinstance(text, str) else str(text)
        # запись в базу журнала — до обрезки, ошибка не должна ронять ответ
        if self.llm_writer is not None:
            try:
                db = args.get('db') if isinstance(args, dict) else None
                grp = args.get('group') if isinstance(args, dict) else None
                self.llm_writer.append(
                    name, args, body, is_error=is_error,
                    duration_ms=duration_ms, db=db or self.active,
                    grp=grp or self.active_group)
            except Exception:  # noqa: BLE001 — журнал не важнее ответа клиенту
                pass
        total = len(body)
        all_lines = body.splitlines() or ['']
        truncated = total > LLM_RESP_CHARS
        if truncated:
            body = body[:LLM_RESP_CHARS]
        blines = body.splitlines() or ['']
        hidden = len(all_lines) - len(blines)
        if len(blines) > LLM_RESP_LINES:
            hidden += len(blines) - LLM_RESP_LINES
            blines = blines[:LLM_RESP_LINES]
        if hidden > 0:
            blines.append(f'… (скрыто строк: {hidden})')
        if truncated:
            blines.append(f'… (обрезано, всего {total} симв.)')
        lines.extend(blines)
        self.llm_log.extend(lines)
        if self.llm_log_sink is not None:
            for ln in lines:
                try:
                    self.llm_log_sink(ln)
                except Exception:  # noqa: BLE001 — эхо не должно ронять ответ
                    pass

    def llm_log_lines(self):
        """Строки журнала запросов LLM для консоли лога (TUI/веб)."""
        return list(self.llm_log)

    # -- реестр баз ----------------------------------------------------------
    def _make_alias(self, path):
        base = os.path.splitext(os.path.basename(path))[0] or 'db'
        alias, num = base, 1
        while alias in self.dbs:
            num += 1
            alias = f'{base}_{num}'
        return alias

    @_synchronized
    def open_db(self, path, alias=None, activate=True):
        """Открывает базу и возвращает её алиас.

        Файл проверяется: должен существовать и содержать таблицу
        meta_object (база знаний confdb). Повторное открытие того же
        файла без явного алиаса возвращает прежний алиас. Если alias
        указан явно и отличается от существующего — создаётся новое
        подключение (позволяет работать с одной базой под разными именами).
        """
        path = os.path.abspath(path)
        known = next((a for a, d in self.dbs.items()
                      if os.path.abspath(d['path']) == path), None)
        if known is not None and alias is None:
            # Повторное открытие без явного алиаса — возвращаем существующий
            if activate:
                self.active = known
            return known
        if not os.path.isfile(path):
            raise UserError(f'файл базы не найден: {path}')
        if alias is not None:
            if not str(alias).strip():
                raise UserError('алиас не может быть пустым')
            alias = str(alias).strip()
            if alias.lower() in (a.lower() for a in self.dbs):
                raise UserError(f'алиас уже занят: {alias}')
        conn = sqlite3.connect(
            f'file:{path}?mode=ro', uri=True,
            check_same_thread=False)  # HTTP-транспорт: потоки под блокировкой
        # sqlite-LOWER не знает кириллицу — регистрируем питоний lower
        conn.create_function(
            'lower_ru', 1, lambda v: v.lower() if isinstance(v, str) else v)
        # регистронезависимый поиск подстроки в больших текстах (тела методов):
        # LIKE сворачивает регистр только для ASCII, поэтому кириллическая игла
        # в нижнем регистре не нашла бы текст в смешанном. Своя функция ещё и
        # в полтора раза быстрее lower_ru(body) LIKE — замер на базе УНФ
        # (241566 методов): 3,6 с против 5,5 с. Регистр сворачиваем у обоих
        # аргументов: функция видна модели через инструмент sql, и требовать
        # от вызывающего заранее переведённой в нижний регистр иглы нельзя —
        # иначе она молча вернула бы ноль
        conn.create_function(
            'body_has', 2,
            lambda body, needle: isinstance(body, str)
            and isinstance(needle, str) and needle.lower() in body.lower())
        # поиск по телам с областью совпадения (код/строки/без комментариев)
        conn.create_function('body_has_scope', 3, body_has_scope)
        try:
            conn.execute('SELECT COUNT(*) FROM meta_object').fetchone()
        except sqlite3.Error:
            conn.close()
            raise UserError(
                f'это не база знаний confdb (нет таблицы meta_object): {path}')
        # FTS5-индекс по телам методов. Неполный не считается: сборку могли
        # прервать (или база собрана с --no-fts), и тогда поиск по телам должен
        # уйти на body_has, а не молча вернуть ноль. Штатная схема — приставные
        # шарды `<база>.fts\0.db…` (writer.build_fts_index); таблица внутри базы
        # поддерживается как прежняя схема. Число методов сверяется с манифестом:
        # чужой/устаревший индекс хуже отсутствующего
        fts = None
        fts_shards = None
        manifest = fts_index_info(path)
        if manifest and int(manifest.get('methods', -1)) == conn.execute(
                'SELECT COUNT(*) FROM method').fetchone()[0]:
            fts_shards = fts_shard_paths(path)
        else:
            try:
                if conn.execute(f'SELECT rowid FROM {FTS_TABLE} LIMIT 1').fetchone():
                    fts = FTS_TABLE
            except sqlite3.Error:
                pass  # индекса нет — будет fallback на body_has
        if alias is None:
            alias = self._make_alias(path)
        # ревизия схемы: 0 у баз, собранных извлекателем до появления штампа
        schema = conn.execute('PRAGMA user_version').fetchone()[0]
        # тип корневого объекта: Configuration (.cf) / ConfigurationExtension
        # (.cfe) / ExternalDataProcessor (.epf) … — чтобы активной в группе
        # делать именно конфигурацию, а не расширение/обработку
        try:
            row = conn.execute(
                'SELECT root_type FROM source ORDER BY id LIMIT 1').fetchone()
            root_type = row[0] if row else None
        except sqlite3.Error:
            root_type = None
        # data_version меняется при каждом чужом COMMIT — основа hot reload:
        # инкрементальное обновление базы из выгрузки (dump.update_db, WAL)
        # подхватывается живым сервером без перезапуска
        try:
            data_version = conn.execute('PRAGMA data_version').fetchone()[0]
        except sqlite3.Error:
            data_version = None
        self.dbs[alias] = {'path': path, 'conn': conn, 'ctx': None, 'fts': fts,
                           'fts_shards': fts_shards, 'fts_conn': None,
                           'schema': int(schema or 0), 'root_type': root_type,
                           'data_version': data_version}
        if activate or self.active is None:
            self.active = alias
        return alias

    @_synchronized
    def close_db(self, alias=None):
        """Закрывает базу (по умолчанию активную); возвращает её алиас."""
        alias = self._alias(alias)
        info = self.dbs.pop(alias)
        info['conn'].close()
        # шарды закрываются под той же блокировкой, что и открываются:
        # иначе поток, ещё держащий кэш, получил бы «Cannot operate on a
        # closed database»
        for shard in info.get('fts_conn') or ():
            shard.close()
        info['fts_conn'] = None
        if self.active == alias:
            self.active = next(iter(self.dbs), None)
        # База уходит и из групп: иначе повторное открытие того же файла
        # (алиас совпадёт) молча вернуло бы её в прежнюю группу
        for aliases in self.groups.values():
            while alias in aliases:
                aliases.remove(alias)
        return alias

    @_synchronized
    def close_all(self):
        """Закрыть ВСЕ соединения: базы, шарды FTS, синтакс-помощник.

        Освобождает файлы баз (Windows: открытое sqlite-соединение держит
        файл, и os.remove в extract/update падает WinError 32). Вызывается
        при остановке HTTP-сервера, когда процесс продолжает жить (панель
        TUI): без этого файлы нельзя пересобрать, не закрыв весь интерфейс.
        """
        for alias in list(self.dbs):
            info = self.dbs.pop(alias)
            try:
                info['conn'].close()
            except sqlite3.Error:
                pass
            for shard in info.get('fts_conn') or ():
                try:
                    shard.close()
                except sqlite3.Error:
                    pass
            info['fts_conn'] = None
        self.active = None
        self.groups = {}
        self.active_group = None
        if self.syntax:
            try:
                self.syntax['conn'].close()
            except sqlite3.Error:
                pass
            self.syntax = None
        if self.llm_writer is not None:
            self.llm_writer.close()
            self.llm_writer = None

    def _alias(self, alias=None):
        """Разрешает алиас (None = активная база); ValueError, если не найден."""
        if not alias:
            if self.active is None:
                raise UserError('нет открытых баз — укажите путь в db_open')
            return self.active
        for key in self.dbs:
            if key.lower() == str(alias).strip().lower():
                return key
        raise UserError(
            f'база не открыта: {alias}' +
            ('; открыты: ' + ', '.join(self.dbs) if self.dbs
             else ' — откройте через db_open'))

    def db_stats(self, alias=None):
        """(объекты, модули, методы) базы — для отчётов пользователю."""
        return self.conn(alias).execute(
            'SELECT (SELECT COUNT(*) FROM meta_object), '
            '(SELECT COUNT(*) FROM module), '
            '(SELECT COUNT(*) FROM method)').fetchone()

    def schema_of(self, alias=None):
        """Ревизия схемы открытой базы (0 = собрана до появления штампа)."""
        return self.dbs[self._alias(alias)]['schema']

    def outdated(self, alias=None):
        """Отказ для базы чужой ревизии схемы; None — если база своей ревизии."""
        return schema_note(self.schema_of(alias))

    def _preferred_active(self, aliases):
        """Какой базе быть активной в группе: конфигурации (.cf), а не расширению.

        Активная база — это ответ по умолчанию для запросов без db/group.
        В группе «конфигурация + расширения/обработки» основной должна быть
        сама конфигурация (root_type Configuration), даже если она указана не
        первой. Если конфигурации в группе нет — первая база.
        """
        opened = [a for a in aliases if a in self.dbs]
        if not opened:
            return None
        for a in opened:
            if self.dbs[a].get('root_type') == 'Configuration':
                return a
        return opened[0]

    # -- группы баз ----------------------------------------------------------
    def create_group(self, name):
        """Создаёт пустую группу баз. Имя группы уникально (регистр не важен)."""
        if not name or not str(name).strip():
            raise UserError('имя группы не может быть пустым')
        name = str(name).strip()
        if name.lower() in (g.lower() for g in self.groups):
            raise UserError(f'группа уже существует: {name}')
        self.groups[name] = []
        if self.active_group is None:
            self.active_group = name
        return name

    def add_group_paths(self, name, paths, activate=False):
        """Открывает базы и регистрирует их как группу с указанным составом.

        Так группа появляется при запуске сервера (CLI --group, TUI) и так же
        в работающий сервер применяется группа из конфига: состав становится
        равным `paths`, прежние базы группы остаются открытыми, но выходят из
        неё. Недоступный файл — ошибка в третьем элементе результата, а не
        обрыв: группу из конфига можно открыть и частично.
        Возвращает (имя, [алиасы], [ошибки]).
        """
        name = str(name).strip() if name else ''
        if not name:
            raise UserError('имя группы не может быть пустым')
        # первой группе (активной группы ещё нет) достаётся активная группа;
        # фиксируем ДО create_group, который сам выставляет active_group
        first_group = self.active_group is None
        # активной базы ещё нет (старт сервера) — тогда группу открываем «с нуля»
        # и активной делаем её конфигурацию. Если активная база уже есть
        # (добавление группы к работающему серверу) — её не трогаем.
        active_was_none = self.active is None
        group = next((g for g in self.groups if g.lower() == name.lower()), None)
        if group is None:
            group = self.create_group(name)
        aliases, errors = [], []
        for path in paths or ():
            try:
                alias = self.open_db(path, activate=False)
            except ValueError as err:
                errors.append(str(err))
                continue
            if alias not in aliases:
                aliases.append(alias)
        self.groups[group] = aliases
        if activate or first_group:
            self.active_group = group
        # активной делаем конфигурацию группы (.cf), а не первую открытую базу:
        # open_db уже мог выставить active на первую базу — переопределяем.
        # Только при явной активации либо когда активной базы ещё не было
        # (старт); добавление группы к работающему серверу active не меняет.
        if aliases and (activate or active_was_none):
            self.active = self._preferred_active(aliases)
        return group, aliases, errors

    def drop_group(self, group_name, close_dbs=True):
        """Удаляет группу; по умолчанию закрывает базы, которые больше никому не нужны.

        База, входящая ещё в одну группу, остаётся открытой — удаление одной
        группы не должно рвать другую. Возвращает (имя, [закрытые алиасы]).
        """
        group_name = str(group_name).strip() if group_name else ''
        if not group_name:
            raise UserError('имя группы не может быть пустым')
        group = next((g for g in self.groups if g.lower() == group_name.lower()), None)
        if group is None:
            raise UserError(f'группа не найдена: {group_name}')
        aliases = list(self.groups[group])
        self.close_group(group)
        closed = []
        if close_dbs:
            for alias in aliases:
                if alias in self.dbs and not any(
                        alias in others for others in self.groups.values()):
                    self.close_db(alias)
                    closed.append(alias)
        return group, closed

    def groups_of(self, alias):
        """Имена групп, в которые входит база (для заголовков ответов)."""
        return [name for name, aliases in self.groups.items() if alias in aliases]

    def add_db_to_group(self, group_name, db_alias):
        """Добавляет базу в группу. База должна быть открыта."""
        if not group_name or not str(group_name).strip():
            raise UserError('имя группы не может быть пустым')
        group_name = str(group_name).strip()
        # Поиск группы без учёта регистра
        actual_group = next((g for g in self.groups if g.lower() == group_name.lower()), None)
        if actual_group is None:
            raise UserError(f'группа не найдена: {group_name}')
        alias = self._alias(db_alias)  # Проверит, что база открыта
        if alias not in self.groups[actual_group]:
            self.groups[actual_group].append(alias)
        return actual_group, alias

    def remove_db_from_group(self, group_name, db_alias):
        """Убирает базу из группы. База не закрывается."""
        if not group_name or not str(group_name).strip():
            raise UserError('имя группы не может быть пустым')
        group_name = str(group_name).strip()
        actual_group = next((g for g in self.groups if g.lower() == group_name.lower()), None)
        if actual_group is None:
            raise UserError(f'группа не найдена: {group_name}')
        alias = self._alias(db_alias)
        if alias in self.groups[actual_group]:
            self.groups[actual_group].remove(alias)
        return actual_group, alias

    def list_groups(self):
        """Возвращает список групп с содержимым."""
        result = []
        for group_name, db_aliases in self.groups.items():
            mark = '*' if group_name == self.active_group else ' '
            dbs_info = []
            for alias in db_aliases:
                if alias in self.dbs:
                    path = self.dbs[alias]['path']
                    dbs_info.append(f'{alias} ({path})')
            result.append({
                'name': group_name,
                'active': group_name == self.active_group,
                'databases': dbs_info,
                'mark': mark
            })
        return result

    def use_group(self, group_name):
        """Делает группу активной; активной базой становится её конфигурация (.cf).

        Без параметра group инструменты работают с активной БАЗОЙ, поэтому
        переключение группы обязано переключать и её: иначе запросы «по
        умолчанию» после group_use продолжали бы ходить в прежнюю конфигурацию.
        Активной делается конфигурация группы (root_type Configuration), а не
        расширение/обработка — см. _preferred_active.
        """
        if not group_name or not str(group_name).strip():
            raise UserError('имя группы не может быть пустым')
        group_name = str(group_name).strip()
        actual_group = next((g for g in self.groups if g.lower() == group_name.lower()), None)
        if actual_group is None:
            raise UserError(f'группа не найдена: {group_name}')
        self.active_group = actual_group
        opened = [a for a in self.groups[actual_group] if a in self.dbs]
        if opened:
            self.active = self._preferred_active(opened)
        return actual_group

    def close_group(self, group_name):
        """Удаляет группу. Базы не закрываются."""
        if not group_name or not str(group_name).strip():
            raise UserError('имя группы не может быть пустым')
        group_name = str(group_name).strip()
        actual_group = next((g for g in self.groups if g.lower() == group_name.lower()), None)
        if actual_group is None:
            raise UserError(f'группа не найдена: {group_name}')
        del self.groups[actual_group]
        if self.active_group == actual_group:
            self.active_group = next(iter(self.groups), None)
        return actual_group

    def get_group_dbs(self, group_name=None):
        """Возвращает список алиасов баз в группе. None = активная группа."""
        if group_name is None:
            if self.active_group is None:
                raise UserError('нет активной группы — укажите имя группы')
            group_name = self.active_group
        actual_group = next((g for g in self.groups if g.lower() == str(group_name).lower()), None)
        if actual_group is None:
            raise UserError(f'группа не найдена: {group_name}')
        return self.groups[actual_group]

    # -- инфраструктура ----------------------------------------------------
    def conn(self, db=None):
        alias = self._alias(db)
        self._refresh_if_changed(alias)
        return self.dbs[alias]['conn']

    def _refresh_if_changed(self, alias):
        """Hot reload: сброс производных кэшей после внешнего обновления базы.

        `PRAGMA data_version` на read-only соединении меняется, когда другая
        транзакция зафиксировала изменения (dump.update_db пишет базу из выгрузки
        in-place в WAL — сервер продолжает отвечать всё обновление и видит новое
        состояние сразу после COMMIT). Сбрасываются: кэш счётчиков, MetaContext,
        BslContext, индексы подписок/uuid и FTS-манифест (обновление пересобрало
        шарды новым поколением — соединения переоткрываются лениво).
        """
        info = self.dbs.get(alias)
        if info is None:
            return
        try:
            ver = info['conn'].execute('PRAGMA data_version').fetchone()[0]
        except sqlite3.Error:
            return
        if ver == info.get('data_version'):
            return
        info['data_version'] = ver
        info['counts'] = {}
        info['ctx'] = None
        info['bsl'] = None
        info['events'] = None
        info['uuids'] = None
        for shard in info.get('fts_conn') or ():
            try:
                shard.close()
            except sqlite3.Error:
                pass
        info['fts_conn'] = None
        try:
            manifest = fts_index_info(info['path'])
            methods = info['conn'].execute(
                'SELECT COUNT(*) FROM method').fetchone()[0]
        except (OSError, sqlite3.Error):
            manifest, methods = None, -1
        if manifest and int(manifest.get('methods', -1)) == methods:
            info['fts_shards'] = fts_shard_paths(info['path'])
        else:
            # индекс отсутствует/устарел — поиск по телам уйдёт на body_has
            info['fts_shards'] = None
            info['fts'] = None

    def count_of(self, sql, params=(), db=None, extra=()):
        """Сколько всего строк набирает поиск (total_count ответа).

        Итог кэшируется на базу: она открыта read-only, поэтому значение не
        устареет, а листание страниц не платит повторным полным проходом —
        для find_methods(text=…) без FTS-индекса это секунды на каждую страницу.
        `extra` входит в ключ: часть условий поиска живёт не в params
        (временная таблица совпадений FTS5 строится из иглы).
        """
        alias = self._alias(db)
        # hot reload: проверка СНАЧАЛА — при попадании в кэш self.conn() не
        # вызывается, и устаревший счётчик заблокировал бы сброс навсегда
        self._refresh_if_changed(alias)
        cache = self.dbs[alias].setdefault('counts', {})
        key = (sql, tuple(params), tuple(extra))
        if key not in cache:
            if len(cache) >= COUNT_CACHE_MAX:
                cache.clear()
            cache[key] = self.conn(db).execute(sql, list(params)).fetchone()[0]
        return cache[key]

    def ctx(self, db=None):
        alias = self._alias(db)
        self._refresh_if_changed(alias)
        info = self.dbs[alias]
        if info['ctx'] is None:
            from .query_lang import MetaContext
            info['ctx'] = MetaContext(info['conn'])
        return info['ctx']

    def resolve_path(self, value, db=None):
        """Русский точечный путь ('Справочник.Х.Форма') -> внутренний слэш-путь."""
        value = (value or '').strip()
        if not value or '/' in value or '.' not in value:
            return value
        parts = value.split('.')
        stems = _type_stems(parts[0])
        if not stems:
            return value
        conn = self.conn(db)
        row = conn.execute(
            'SELECT id, path FROM meta_object WHERE name=? AND type IN (%s)'
            % ','.join('?' * len(stems)), [parts[1]] + stems).fetchone()
        if not row:
            return value
        oid, path = row
        for name in parts[2:]:
            row = conn.execute(
                'SELECT id, path FROM meta_object '
                'WHERE parent_id=? AND name=? ORDER BY ord', (oid, name)).fetchone()
            if not row:
                return value
            oid, path = row
        return path

    def _object_missing_note(self, path, db=None):
        """«объект не найден», если пути нет в meta_object; иначе None.

        Фильтр path обязан отличать «объект не существует» от «у объекта нет
        совпадений»: переданная категория («Документ») вместо пути конкретного
        объекта — не объект, и голый «ничего не найдено» вводит в заблуждение.
        """
        if self.conn(db).execute(
                'SELECT 1 FROM meta_object WHERE path=? LIMIT 1',
                (path,)).fetchone():
            return None
        return (f'объект не найден: {path}. Укажите путь конкретного объекта '
                f'(например Document/ИмяДокумента или Документ.ИмяДокумента), '
                f'а не категорию; список объектов — find_objects.')

    @_synchronized
    def handle(self, msg):
        method = msg.get('method')
        msg_id = msg.get('id')
        if method == 'initialize':
            return {'jsonrpc': '2.0', 'id': msg_id, 'result': {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {}},
                'serverInfo': {'name': '1confdb-knw', 'version': '1.0'},
                'instructions': PRIMER}}
        if msg_id is None or (method or '').startswith('notifications/'):
            return None  # уведомления
        if method == 'ping':
            return {'jsonrpc': '2.0', 'id': msg_id, 'result': {}}
        if method == 'tools/list':
            return {'jsonrpc': '2.0', 'id': msg_id,
                    'result': {'tools': [t.spec() for t in TOOLS]}}
        if method == 'tools/call':
            params = msg.get('params', {})
            name = params.get('name')
            args = params.get('arguments', {}) or {}
            tool = next((t for t in TOOLS if t.name == name), None)
            if tool is None:
                self._log_llm_call(name, args, f'unknown tool: {name}',
                                   is_error=True)
                return {'jsonrpc': '2.0', 'id': msg_id, 'error': {
                    'code': -32602, 'message': f'unknown tool: {name}'}}
            started = time.perf_counter()
            try:
                text = tool.run(self, **args)
                self._log_llm_call(
                    name, args, text,
                    duration_ms=int((time.perf_counter() - started) * 1000))
                return {'jsonrpc': '2.0', 'id': msg_id, 'result': {
                    'content': [{'type': 'text', 'text': text}]}}
            except FanoutError as err:
                # групповой вызов, в котором отказали все базы: секции видны,
                # но это отказ вызова — частичного ответа здесь нет
                self._log_llm_call(
                    name, args, str(err), is_error=True,
                    duration_ms=int((time.perf_counter() - started) * 1000))
                return {'jsonrpc': '2.0', 'id': msg_id, 'result': {
                    'content': [{'type': 'text', 'text': str(err)}],
                    'isError': True}}
            except Exception as err:  # noqa: BLE001 — ошибка инструмента, не сервера
                self._log_llm_call(
                    name, args, error_text(err), is_error=True,
                    duration_ms=int((time.perf_counter() - started) * 1000))
                return {'jsonrpc': '2.0', 'id': msg_id, 'result': {
                    'content': [{'type': 'text', 'text': error_text(err)}],
                    'isError': True}}
        return {'jsonrpc': '2.0', 'id': msg_id, 'error': {
            'code': -32601, 'message': f'method not found: {method}'}}

    # -- инструменты ---------------------------------------------------------
    def find_objects(self, mask, type=None, limit=20, offset=0,
                     db=None):  # noqa: A002
        like = f'%{mask}%'
        # имена в 1С пишутся Слитно, а маски часто приходят с пробелами
        # и в другой раскладке регистра
        like_ns = f'%{mask.replace(" ", "").lower()}%'
        # русский точечный путь ('Документ.АвансовыйОтчет') — та же форма, что
        # принимает object_card/resolve_path; ищем и по ней (type_ru.имя),
        # иначе маска из карточки не находила объект (отзыв LLM 2026-11-30)
        where = ('(name LIKE ? OR path LIKE ? '
                 "OR lower_ru(REPLACE(name, ' ', '')) LIKE ? "
                 "OR lower_ru(REPLACE(path, ' ', '')) LIKE ? "
                 "OR (type_ru || '.' || name) LIKE ? "
                 "OR lower_ru(type_ru || '.' || REPLACE(name, ' ', '')) LIKE ?)")
        params = [like, like, like_ns, like_ns, like, like_ns]
        if type:
            where += ' AND (type = ? OR type_ru = ?)'
            params += [type, type]
        limit, offset = page_limit(limit), page_offset(offset)
        total = self.count_of(f'SELECT COUNT(*) FROM meta_object WHERE {where}',
                              params, db)
        if not total:
            return 'ничего не найдено'
        # порядок стабилен: id разрывает равенство путей, иначе страница
        # с offset повторяет и теряет строки на границе
        rows = self.conn(db).execute(
            'SELECT path, type, type_ru, name FROM meta_object '
            f'WHERE {where} ORDER BY length(path), path, id LIMIT ? OFFSET ?',
            params + [limit, offset]).fetchall()
        out = [f'{ru_path(p)} — {ru} ({t})' for p, t, ru, _ in rows]
        out.append('… ' + page_note(total, offset, len(rows)))
        return '\n'.join(out)

    def _subscription_card(self, q, path, db=None, limit=0, offset=0, source=None):
        """Строки подписки на событие; [] — заголовок не распознан."""
        entry = self.event_index(db)['by_path'].get(path)
        if not entry:
            return []
        found = 0
        if entry['handler'] and entry['handler_method']:
            found = q('SELECT COUNT(*) FROM method mt '
                      'JOIN module m ON m.id=mt.module_id '
                      'JOIN meta_object o ON o.id=m.object_id '
                      'WHERE o.path=? AND LOWER(mt.name)=LOWER(?)',
                      (entry['handler'], entry['handler_method'])).fetchone()[0]
        return _subscription_lines(entry, bool(found), limit, offset, source)

    def object_card(self, path, db=None, sections=None, limit=0, offset=0,
                    source=None):
        path = self.resolve_path(path, db)
        q = self.conn(db).execute
        row = q('SELECT type, type_ru, name, comment, header_json '
                'FROM meta_object WHERE path=?', (path,)).fetchone()
        if not row:
            return f'объект не найден: {path}'
        # выбор разделов карточки (отзыв LLM 2026-11-13): большие карточки
        # документов с десятками табличных частей обрезались клиентом целиком
        if sections:
            chosen = {s.strip().lower()
                      for s in re.split(r'[,\s]+', str(sections)) if s.strip()}
            unknown = chosen - set(CARD_SECTIONS)
            if unknown:
                raise UserError(
                    'неизвестные разделы карточки: ' + ', '.join(sorted(unknown))
                    + '; доступны: ' + ', '.join(CARD_SECTIONS))
        else:
            chosen = set(CARD_SECTIONS)

        def want(sec):
            return sec in chosen

        oid = q('SELECT id FROM meta_object WHERE path=?', (path,)).fetchone()[0]
        # тип — русским именем, как в конфигураторе: английский stem остаётся
        # в колонке type и в списках find_objects, но не в паспорте. TYPE_RU
        # важнее сохранённого type_ru — в базах, собранных до исправления ключа
        # ChartOfCharacteristicType, в type_ru лежит английский stem
        kind = TYPE_RU.get(row[0]) or row[1] or row[0]
        out = [f'{ru_path(path)} — {kind}, имя {row[2]}' +
               (f'; комментарий: {row[3]}' if row[3] else '')]
        # свойства регистра (периодичность, режим записи)
        out.extend(_register_card_info(row[0], row[4]))
        # целевое пространство имён пакета XDTO
        out.extend(header_props.xdto_props(row[0], row[4]))
        if row[0] == 'EventSubscription':
            out.extend(self._subscription_card(q, path, db, limit, offset, source))
        if row[0] == 'ExchangePlan':
            items = header_props.exchange_plan_content(row[0], row[4])
            if items:
                if header_props.is_uuid(items[0]):
                    out.extend(_exchange_plan_lines(items, self.uuid_map(db)))
                else:
                    # база из выгрузки: состав — строки «Класс.Имя»
                    out.extend(_exchange_plan_lines_named(items, q))
        attrs = q('SELECT name, type_str FROM meta_attribute '
                  'WHERE object_id=? AND tabular IS NULL ORDER BY ord',
                  (oid,)).fetchall() if want('attrs') else []
        kinds = (header_props.register_field_kinds(row[4])
                 if row[0] in _REGISTER_TYPES else {})
        if want('attrs'):
            if kinds:
                # у регистра измерения/ресурсы/реквизиты показываются раздельно:
                # по плоскому списку не понять, что входит в ключ записи
                groups = {}
                for name, tstr in attrs:
                    groups.setdefault(kinds.get(name, 'Прочие поля'), []).append(
                        f'{name}: {ru_type_str(tstr) or "тип не извлечён"}')
                for kind in header_props.REGISTER_KINDS + ('Прочие поля',):
                    if kind in groups:
                        out.append(f'{kind}: ' + '; '.join(groups[kind]))
                if not attrs:
                    out.append('Реквизиты: нет')
            else:
                if not attrs and row[0].endswith('Form'):
                    # у формы реквизиты живут в form_attribute (раздел forms),
                    # а не в meta_attribute; «нет» вводило в заблуждение
                    nfa = q('SELECT COUNT(*) FROM form_attribute '
                            'WHERE form_id=?', (oid,)).fetchone()[0]
                    if nfa:
                        out.append(f'Реквизиты формы ({nfa}) — в разделе forms')
                    else:
                        out.append('Реквизиты формы не извлечены (форма '
                                   'заимствована расширением — базовые реквизиты '
                                   'наследуются) либо отсутствуют')
                else:
                    out.append('Реквизиты: ' + ('; '.join(
                        f'{n}: {ru_type_str(t) or "тип не извлечён"}' for n, t in attrs)
                        if attrs else 'нет'))
            # стандартные реквизиты платформы (Код/Наименование/Номер…): их
            # наличие задаёт заголовок, и у объектов с длиной кода 0 реквизита
            # Код нет — карточка показывает применимый набор (2026-12-15)
            std = header_props.standard_attributes(row[0], row[4])
            if std:
                std_names, std_disabled = std
                std_line = 'Стандартные реквизиты: ' + ', '.join(std_names)
                if std_disabled:
                    std_line += ' (' + '; '.join(std_disabled) + ')'
                out.append(std_line)
        tabs = q('SELECT t.name, a.name, a.type_str FROM meta_tabular t '
                 'LEFT JOIN meta_attribute a ON a.object_id=t.object_id '
                 'AND a.tabular=t.name WHERE t.object_id=? '
                 'ORDER BY t.ord, a.ord', (oid,)).fetchall() \
            if want('tabulars') else []
        tab_sections = {}
        for sec, fname, ftype in tabs:
            # у секции без извлечённых полей LEFT JOIN даёт одну строку с NULL:
            # это не поле с именем None, а отсутствующий состав
            tab_sections.setdefault(sec, [])
            if fname is not None:
                tab_sections[sec].append(
                    f'{fname}: {ru_type_str(ftype) or "тип не извлечён"}')
        # сколько полей объявляет сама конфигурация — без этого пустую секцию
        # не отличить от пробела извлечения
        declared = tabular_field_counts(row[4]) if want('tabulars') else {}
        for sec, fields in tab_sections.items():
            if fields:
                # пагинация полей секции (limit/offset) — для очень длинных
                # табличных частей; без limit печатаются все поля
                if limit and limit > 0:
                    shown = fields[offset:offset + limit]
                    tail = (f' (показано {offset + 1}–{offset + len(shown)} '
                            f'из {len(fields)}; limit/offset)')
                    out.append(f'Табличная часть {sec}: '
                               + ('; '.join(shown) if shown
                                  else 'поля вне диапазона offset') + tail)
                else:
                    out.append(f'Табличная часть {sec}: ' + '; '.join(fields))
            elif declared.get(sec) == 0:
                # в конфигурации у секции не объявлено ни одного поля: это факт,
                # а не пробел извлечения
                out.append(f'Табличная часть {sec}: полей не объявлено')
            else:
                out.append(f'Табличная часть {sec}: полей не извлечено')
        if row[0] == 'Enum' and want('enum'):
            out.extend(self._enum_card_lines(q, oid, row[4]))
        if (row[0] or '').endswith('Form') and want('forms'):
            out.extend(self._form_card_lines(q, oid))
            if q("SELECT 1 FROM file WHERE object_id=? AND data IS NOT NULL "
                 "AND (path LIKE '%/Form.xml' OR path='Form.xml' OR path LIKE '%.elem.json') "
                 "LIMIT 1", (oid,)).fetchone():
                out.append(f'Описание макета на BSL — form_bsl(path="{ru_path(path)}").')
        oprops = q('SELECT name, value FROM object_property '
                   'WHERE object_id=? ORDER BY ord', (oid,)).fetchall() \
            if want('props') else []
        if oprops:
            out.extend(self._object_property_lines(oprops))
        if row[0] in ('HTTPService', 'WebService') and want('api'):
            out.extend(self._service_card_lines(q, oid, row[0]))
        predef = q('SELECT ord, parent_ord, name, code, display FROM predefined '
                   'WHERE object_id=? ORDER BY ord', (oid,)).fetchall() \
            if want('predefined') else []
        if predef:
            out.extend(_predefined_lines(q, oid, predef, row[0]))
        subs = self.event_index(db)['by_source'].get(path) \
            if want('subscriptions') else None
        if subs:
            # платформа вызывает эти обработчики сама: в коде объекта
            # таких вызовов нет, и без этой строки их не найти
            out.append(_source_subscriptions_line(subs))
        mods = q('SELECT code_name, context FROM module WHERE object_id=?',
                 (oid,)).fetchall() if want('modules') else []
        if mods:
            out.append('Модули: ' + ', '.join(
                c + (f' [{x}]' if x else '') for c, x in mods))
        if want('children'):
            out.extend(self._children_lines(q, oid))
        nskd = q('SELECT COUNT(*) FROM skd_query WHERE object_id=?',
                 (oid,)).fetchone()[0] if want('skd') else 0
        if nskd:
            out.append(f'Запросов СКД: {nskd} (см. skd_of)')
        if row[0] == 'XDTOPackage' and want('xdto'):
            # состав пакета в паспорт не печатается: типов бывает сотни
            ntypes, nprops = q(
                'SELECT (SELECT COUNT(*) FROM xdto_type WHERE object_id=?),'
                ' (SELECT COUNT(*) FROM xdto_property WHERE object_id=?)',
                (oid, oid)).fetchone()
            if ntypes or nprops:
                # пакет может не содержать типов, но объявлять свойства сам
                out.append(f'Типов XDTO: {ntypes}, свойств: {nprops} (см. xdto_of)')
        fwd = [r[0] for r in q(
            'SELECT DISTINCT t.path FROM attribute_ref r '
            'JOIN meta_attribute a ON a.id=r.attribute_id '
            'JOIN meta_object v ON v.id=a.object_id '
            'JOIN meta_object t ON t.id=r.object_id '
            'WHERE v.path=? AND t.path IS NOT NULL LIMIT 12', (path,))] \
            if want('refs') else []
        if fwd:
            out.append('Ссылается на: ' + ', '.join(ru_path(p) for p in fwd))
        rev = [r[0] for r in q(
            'SELECT DISTINCT v.path FROM attribute_ref r '
            'JOIN meta_attribute a ON a.id=r.attribute_id '
            'JOIN meta_object v ON v.id=a.object_id '
            'JOIN meta_object t ON t.id=r.object_id '
            'WHERE t.path=? LIMIT 12', (path,))] if want('refs') else []
        if rev:
            out.append('На него ссылаются: ' + ', '.join(ru_path(p) for p in rev))
        if sections:
            out.append('Разделы: ' + ', '.join(sorted(chosen))
                       + ' (полная карточка — без sections)')
        return '\n'.join(out)

    @staticmethod
    def _enum_card_lines(q, oid, header_json):
        """Значения перечисления с синонимами; различает «нет» и «не извлечено».

        Имя значения — то, что возвращает Строка(Перечисление.Х.Значение);
        синоним — человекочитаемое представление (enum_value.synonym),
        показывается, когда отличается от имени.
        """
        vals = q('SELECT name, synonym FROM enum_value WHERE object_id=? '
                 'ORDER BY ord', (oid,)).fetchall()
        if vals:
            parts = [n + (f' ({s})' if s and s != n else '') for n, s in vals]
            return [f'Значения ({len(vals)}): ' + '; '.join(parts)]
        declared = enum_value_count(header_json)
        if declared == 0:
            return ['Значения: не объявлено (перечисление пустое)']
        if declared:
            return [f'Значения: не извлечено (объявлено {declared}) — '
                    f'пересоберите базу']
        return ['Значения: не извлечены либо не объявлены (состав неизвестен)']

    @staticmethod
    def _form_card_lines(q, form_id):
        """Содержимое формы: реквизиты, команды, события, параметры.

        Команды и события показывают обработчик (метод модуля формы);
        реквизиты — тип и признак основного. Таблицы form_attribute/
        form_command/form_event/form_parameter доступны и через sql.
        """
        out = []
        attrs = q('SELECT name, type_str, main_attr FROM form_attribute '
                  'WHERE form_id=? ORDER BY ord', (form_id,)).fetchall()
        if attrs:
            parts = [n + (': ' + ru_type_str(t) if t else '') +
                     (' [основной]' if m else '') for n, t, m in attrs]
            out.append(f'Реквизиты формы ({len(attrs)}): ' + '; '.join(parts))
        cmds = q('SELECT name, action FROM form_command WHERE form_id=? '
                 'ORDER BY ord', (form_id,)).fetchall()
        if cmds:
            parts = [n + (f' → {a}' if a else '') for n, a in cmds]
            out.append(f'Команды формы ({len(cmds)}): ' + '; '.join(parts))
        evs = q('SELECT event, handler FROM form_event WHERE form_id=? '
                'ORDER BY ord', (form_id,)).fetchall()
        if evs:
            parts = [(f'{e} → {h}' if e else h) for e, h in evs]
            out.append(f'События формы ({len(evs)}): ' + '; '.join(parts))
        pars = q('SELECT name, type_str, key_param FROM form_parameter '
                 'WHERE form_id=? ORDER BY ord', (form_id,)).fetchall()
        if pars:
            parts = [n + (': ' + ru_type_str(t) if t else '') +
                     (' [ключевой]' if k else '') for n, t, k in pars]
            out.append(f'Параметры формы ({len(pars)}): ' + '; '.join(parts))
        if not out:
            out.append('Содержимое формы не извлечено: форма заимствована '
                       'расширением (базовые реквизиты/команды/параметры '
                       'наследуются и в расширении не хранятся) либо метаданные '
                       'формы не разобраны.')
        return out

    @staticmethod
    def _object_property_lines(props):
        """Свойства-ссылки объекта: обработчик, место хранения, тип, составы."""
        out = []
        comp_names = ('RegisteredDocument', 'Document', 'RegisterRecord')
        comp_labels = {'RegisteredDocument': 'Документы журнала',
                       'Document': 'Документы последовательности',
                       'RegisterRecord': 'Регистры документа (проводки)'}
        labels = {'MethodName': 'Обработчик', 'Location': 'Хранится в',
                  'Use': 'Хранится в', 'Type': 'Тип', 'Group': 'Группа',
                  'ParameterUseMode': 'Режим параметра',
                  'CommandParameterType': 'Тип параметра', 'Value': 'Значение',
                  'NumberType': 'Тип номера', 'NumberLength': 'Длина номера',
                  'NumberAllowedLength': 'Допустимая длина',
                  'NumberPeriodicity': 'Периодичность',
                  'CheckUnique': 'Контроль уникальности',
                  'LocationURL': 'Адрес WSDL',
                  'ExternalIntegrationServiceAddress': 'Адрес сервиса',
                  'RootURL': 'Корневой URL', 'Namespace': 'Пространство имён'}
        comps = {}
        for n, v in props:
            if n in comp_names:
                comps.setdefault(n, []).append(v)
            else:
                out.append(f'{labels.get(n, n)}: {v}')
        for n, vs in comps.items():
            out.append(f'{comp_labels[n]} ({len(vs)}): '
                       + ', '.join(ru_path(v) for v in vs))
        return out

    @staticmethod
    def _service_card_lines(q, oid, otype):
        """Карта API сервиса: HTTP-методы (глагол, URL-шаблон, обработчик)
        либо операции веб-сервиса (имя → обработчик, тип возврата).

        Каждый маршрут — отдельной строкой; методы модуля, не привязанные ни
        к одному маршруту, показываются отдельно (отзыв LLM 2026-11-13: нельзя
        было отличить отсутствие привязки от ограничения извлечения).
        """
        out = []
        if otype == 'HTTPService':
            rows = q('SELECT url_template, http_method, handler FROM http_method '
                     'WHERE object_id=? ORDER BY ord', (oid,)).fetchall()
            if rows:
                out.append(f'Методы HTTP ({len(rows)}):')
                for t, m, h in rows:
                    if h:
                        out.append(f'  {m or "?"} {t or ""} → обработчик {h}')
                    else:
                        out.append(f'  {m or "?"} {t or ""} '
                                   '(обработчик не назначен)')
            else:
                out.append('Методы HTTP: маршруты не извлечены')
            handlers = {(h or '').lower() for _, _, h in rows}
            methods = [r[0] for r in q(
                'SELECT mt.name FROM method mt JOIN module m '
                'ON m.id=mt.module_id WHERE m.object_id=? ORDER BY mt.id',
                (oid,))]
            unbound = [n for n in methods if n.lower() not in handlers]
            if unbound:
                out.append(f'Обработчики без маршрута ({len(unbound)}): '
                           + ', '.join(unbound))
                out.append('  (маршруты извлечены из URL-шаблонов; метод без '
                           'маршрута может вызываться из кода, либо его '
                           'привязка не извлечена)')
        else:
            rows = q('SELECT name, procedure_name, return_type, transactioned '
                     'FROM webservice_operation WHERE object_id=? ORDER BY ord',
                     (oid,)).fetchall()
            if rows:
                parts = [n + (f' → {p}' if p else '')
                         + (f' : {r}' if r else '')
                         + (' [транзакция]' if t else '')
                         for n, p, r, t in rows]
                out.append(f'Операции ({len(rows)}): ' + '; '.join(parts))
        return out

    @staticmethod
    def _children_lines(q, oid):
        """Строки вложенных объектов: формы, команды, макеты.

        Путь к ним — '<путь родителя>.<имя>', поэтому имена достаточно
        перечислить: object_card/get_method принимают его целиком.
        """
        buckets = {}
        for name, ktype in q('SELECT name, type FROM meta_object '
                             'WHERE parent_id=? ORDER BY ord', (oid,)):
            if ktype.endswith('Form'):
                key = 'Формы'
            elif ktype.endswith('Command'):
                key = 'Команды'
            elif ktype.endswith('Template'):
                key = 'Макеты'
            else:
                key = 'Прочие подобъекты'
            buckets.setdefault(key, []).append(name)
        lines = []
        for key in ('Формы', 'Команды', 'Макеты', 'Прочие подобъекты'):
            if key in buckets:
                lines.append(f'{key}: ' + ', '.join(buckets[key]))
        return lines

    def configuration_info(self, db=None):
        """Паспорт базы: тип файла, имя, версия, режим совместимости."""
        alias = self._alias(db)
        props = self.cfg_props(alias)
        if not props:
            return 'корневой объект конфигурации не найден'
        root_type = props.get('root_type')
        kind, _ext = header_props.kind_of(root_type, props.get('root_type_ru'),
                                          props.get('source_file'))
        head = f'{kind or "?"}: {props.get("name") or "?"}'
        if props.get('synonym') and props['synonym'] != props.get('name'):
            head += f' ({props["synonym"]})'
        out = [head]
        root_ru = props.get('root_type_ru')
        # type_ru в meta_object допускает NULL — без запасного варианта
        # получилось бы «Тип корня: None (Configuration)»
        out.append('Тип корня: '
                   + (f'{root_ru} ({root_type})' if root_ru and root_type
                      else (root_ru or root_type or '?')))
        out.append(f'Версия {header_props.version_noun(kind)}: '
                   + (props.get('version') or 'в файле не указана'))
        if props.get('name_prefix'):
            out.append(f'Префикс имён расширения: {props["name_prefix"]}')
        out.append('Режим совместимости: '
                   + header_props.compatibility_line(
                       root_type, props.get('compatibility')))
        out.append('Версия платформы: в файле конфигурации не хранится '
                   '(см. режим совместимости)')
        if props.get('obj_version'):
            out.append(f'Формат метаданных (obj_version): {props["obj_version"]}')
        src = _source_row(self.conn(db))
        if src:
            if src.get('file'):
                out.append(f'Источник выгрузки: {src["file"]}')
            # отпечаток исходника — способ убедиться, что две базы собраны из
            # одного и того же файла (и что повторное извлечение не нужно)
            out.append(sha_line(src.get('file_sha256'), src.get('file_size')))
            if src.get('skipped_objects'):
                out.append(f'База неполная. Пропущено объектов: {src["skipped_objects"]}')
            if src.get('created'):
                out.append(f'База знаний собрана: {src["created"]}')
            if src.get('root_uuid'):
                out.append(f'UUID корня: {src["root_uuid"]}')
            # версия извлекателя: для баз до ревизии 7 (2026-10-09) будет None
            if src.get('extractor_version'):
                out.append(f'Версия извлекателя: {src["extractor_version"]}')
            else:
                out.append('Версия извлекателя: не сохранена (база собрана '
                           'раньше, чем появился штамп; пересобрать — confdb extract --force)')
        # ревизия схемы и доступные возможности
        schema_rev = self.dbs[alias].get('schema', 0)
        out.append(f'Ревизия схемы базы: {schema_rev}')
        capabilities = []
        conn = self.conn(db)
        # права ролей
        if conn.execute('SELECT name FROM sqlite_master WHERE type=? AND name=?',
                        ('table', 'role_rights_state')).fetchone():
            capabilities.append('права ролей')
        # FTS по телам методов
        if self.dbs[alias].get('fts') or self.dbs[alias].get('fts_shards'):
            capabilities.append('FTS по телам методов')
        # XDTO
        if conn.execute('SELECT name FROM sqlite_master WHERE type=? AND name=?',
                        ('table', 'xdto_import')).fetchone():
            capabilities.append('XDTO')
        # СКД
        nskd_check = conn.execute('SELECT COUNT(*) FROM skd_query').fetchone()[0]
        if nskd_check > 0:
            capabilities.append(f'СКД ({nskd_check} запросов)')
        if capabilities:
            out.append('Доступные возможности: ' + ', '.join(capabilities))
        else:
            out.append('Доступные возможности: базовые (объекты, модули, атрибуты)')
        nobj, nmod, nmeth = self.db_stats(db)
        nskd = self.conn(db).execute(
            'SELECT COUNT(*) FROM skd_query').fetchone()[0]
        out.append(f'Состав: объектов {nobj}, модулей {nmod}, методов {nmeth}, '
                   f'запросов СКД {nskd}')
        return '\n'.join(out)

    # -- сравнение двух баз --------------------------------------------------
    def _comparison_meta(self, aliases, expect):
        if expect is not None and not isinstance(expect, dict):
            raise UserError('expect должен быть словарём {алиас: SHA-256 или префикс}')
        meta = {alias: _db_meta(self, alias) for alias in aliases}
        names = {alias.lower(): alias for alias in aliases}
        for key, want in (expect or {}).items():
            alias = names.get(str(key).lower())
            if alias is None:
                raise UserError(f'база «{key}» из expect не участвует в сравнении')
            if not isinstance(want, str) or not re.fullmatch(r'[0-9a-fA-F]{1,64}', want):
                raise UserError(f'база «{alias}»: ожидается SHA-256 или его префикс')
            note = self._sha_note(alias, want)
            if note:
                raise UserError(f'база «{alias}»: {note}')
        return meta

    @staticmethod
    def _comparison_notes(meta):
        lines, incomplete = [], []
        for alias, entry in meta.items():
            source = entry['source']
            lines.append(f'  {alias} — ' + sha_line(source['file_sha256']))
            if source['skipped_objects']:
                incomplete.append(f'Неполная база «{alias}». При извлечении пропущено '
                                  f'объектов {source["skipped_objects"]}.')
        return lines + incomplete, incomplete

    def compare_object(self, path, db_left, db_right, path_right=None,
                       limit=100, offset=0, format='text', expect=None):
        """Различия одного объекта в двух базах знаний.

        Различия — структурированные элементы DiffItem со стабильными id
        (секция:ключ); текстовая выдача листается limit/offset, а футер
        сообщает итог и offset продолжения. format='json' возвращает те же
        элементы в едином конверте со счётчиками полноты.
        """
        left_alias = self._alias(db_left)
        right_alias = self._alias(db_right)
        conn_l, conn_r = self.conn(left_alias), self.conn(right_alias)
        with compare.read_snapshots(conn_l, conn_r):
            meta = self._comparison_meta((left_alias, right_alias), expect)
            left_path = self.resolve_path(path, left_alias)
            right_path = self.resolve_path(path_right or path, right_alias)
            left = compare.object_snapshot(conn_l, left_path)
            right = compare.object_snapshot(conn_r, right_path)
        notes, incomplete = self._comparison_notes(meta)
        limit, offset = page_limit(limit), page_offset(offset)
        title = ru_path(left_path if left else right_path) or path
        items = (compare.compute_diff(left, right, left_alias, right_alias,
                                      fmt_type=ru_type_str)
                 if left is not None and right is not None else [])
        total = len(items)
        end = min(offset + limit, total)
        page = items[offset:end]

        if format == 'json':
            meta_l, meta_r = meta[left_alias], meta[right_alias]
            data = {
                'object': {'title': title,
                           'path_left': left_path, 'path_right': right_path},
                'db_right': {k: meta_r[k] for k in
                             ('alias', 'path', 'group', 'schema_revision',
                              'extractor_version', 'source')},
                'items': [{'id': it.id, 'section': it.section,
                           'kind': it.kind, 'description': it.description}
                          for it in page],
            }
            status = 'incomplete' if incomplete else 'ok'
            completeness = {'total': total, 'shown': len(page),
                            'offset': offset,
                            'next_offset': end if end < total else None}
            if left is None and right is None:
                status = 'incomplete' if incomplete else 'error'
                data['error'] = (f'объект не найден ни в базе «{left_alias}», '
                                 f'ни в базе «{right_alias}»')
                completeness = {}
            elif left is None:
                data['only_in'] = right_alias
            elif right is None:
                data['only_in'] = left_alias
            env = _json_envelope('compare_object', meta_l, data,
                                 status=status, completeness=completeness,
                                 limits=incomplete)
            return json.dumps(env, ensure_ascii=False, indent=2)

        head = [f'Сравнение объекта: {title}',
                f'  {left_alias}: {self.dbs[left_alias]["path"]} '
                f'(путь {left_path})',
                f'  {right_alias}: {self.dbs[right_alias]["path"]} '
                f'(путь {right_path})'] + notes
        if left is None and right is None:
            head.append(f'объект не найден ни в базе «{left_alias}», '
                        f'ни в базе «{right_alias}»')
            return '\n'.join(head)
        if left is None:
            head.append(f'объект есть только в базе «{right_alias}»; '
                        f'в базе «{left_alias}» его нет')
            return '\n'.join(head)
        if right is None:
            head.append(f'объект есть только в базе «{left_alias}»; '
                        f'в базе «{right_alias}» его нет')
            return '\n'.join(head)
        head.append(
            f'Состав ({left_alias} / {right_alias}): реквизитов и полей '
            f'{len(left["attrs"])} / {len(right["attrs"])}, методов '
            f'{len(left["methods"])} / {len(right["methods"])}, модулей '
            f'{len(left["modules"])} / {len(right["modules"])}, запросов СКД '
            f'{len(left["skd"])} / {len(right["skd"])}')
        head.append('Различий нет в сравниваемых разделах объекта'
                    if not items else f'Различия (всего {total}):')
        return '\n'.join(head + compare.format_diff(items, limit, offset))

    def method_diff(self, path, code_name, name, db_left, db_right, context=3,
                    path_right=None, code_name_right=None, name_right=None, expect=None):
        """Точное сравнение одного метода в двух базах.

        Объявление (параметры и значения по умолчанию, Экспорт, директивы),
        исполняемый текст (unified diff) и комментарии — отдельные разделы.
        """
        left_alias = self._alias(db_left)
        right_alias = self._alias(db_right)
        conn_l, conn_r = self.conn(left_alias), self.conn(right_alias)
        code_right, method_right = code_name_right or code_name, name_right or name
        with compare.read_snapshots(conn_l, conn_r):
            meta = self._comparison_meta((left_alias, right_alias), expect)
            left_path = self.resolve_path(path, left_alias)
            right_path = self.resolve_path(path_right or path, right_alias)
            left_row = self._method_row(left_path, code_name, name, left_alias)
            right_row = self._method_row(right_path, code_right, method_right, right_alias)
        notes, _ = self._comparison_notes(meta)
        head = [f'Сравнение метода: {name}',
                f'  {left_alias}: {left_path} ({code_name})',
                f'  {right_alias}: {right_path} ({code_right}) :: {method_right}'] + notes
        if not left_row and not right_row:
            head.append('метод не найден ни в одной базе')
            return '\n'.join(head)
        if not left_row:
            head.append(f'метод есть только в {right_alias}')
            return '\n'.join(head)
        if not right_row:
            head.append(f'метод есть только в {left_alias}')
            return '\n'.join(head)
        res = compare.method_compare(left_row, right_row, context=int(context))
        return '\n'.join(head + compare.format_method_compare(
            res, left_alias, right_alias))

    def extension_diff(self, extension_db, base_db, base_db_new=None,
                       limit=30, expect=None):
        """Что делает расширение относительно основной конфигурации.

        base_db_new — новый релиз основной конфигурации: с ним матрица
        перехватов показывает, как каждая цель изменилась между двумя
        релизами (feedback п.3).
        """
        ext_alias = self._alias(extension_db)
        base_alias = self._alias(base_db)
        new_alias = self._alias(base_db_new) if base_db_new else None
        aliases = (ext_alias, base_alias, new_alias) if new_alias else (ext_alias, base_alias)
        conns = [self.conn(alias) for alias in aliases]
        with compare.read_snapshots(*conns):
            meta = self._comparison_meta(aliases, expect)
            ext, base = self.cfg_props(ext_alias), self.cfg_props(base_alias)
            new_props = self.cfg_props(new_alias) if new_alias else None
            report = compare.extension_report(
                *conns, fmt=ru_path, prefix=ext.get('name_prefix'),
                limit=page_limit(limit), fmt_type=ru_type_str)
        notes, _ = self._comparison_notes(meta)
        out = []
        name = ext.get('name') or ext_alias
        extra = [text for text in (
            f'версия {ext["version"]}' if ext.get('version') else None,
            f'режим совместимости {ext["compatibility"]}'
            if ext.get('compatibility') else None) if text]
        out.append(f'Расширение: {name}'
                   + (' (' + '; '.join(extra) + ')' if extra else ''))
        if ext.get('name_prefix'):
            out.append(f'Префикс имён новых объектов: {ext["name_prefix"]}')
        out.append(f'  база {ext_alias}: {self.dbs[ext_alias]["path"]}')
        base_name = base.get('name') or base_alias
        base_ver = f' {base["version"]}' if base.get('version') else ''
        out.append(f'Основная конфигурация: {base_name}{base_ver}')
        out.append(f'  база {base_alias}: {self.dbs[base_alias]["path"]}')
        if new_alias:
            new_name = new_props.get('name') or new_alias
            new_ver = (f' {new_props["version"]}'
                       if new_props.get('version') else '')
            out.append(f'Новый релиз основной конфигурации: '
                       f'{new_name}{new_ver}')
            out.append(f'  база {new_alias}: {self.dbs[new_alias]["path"]}')
        if ext.get('root_type') != 'ConfigurationExtension':
            out.append(f'Внимание: корень базы {ext_alias} — '
                       f'{ext.get("root_type_ru") or ext.get("root_type")}, '
                       'а не расширение конфигурации; отчёт показывает '
                       'различия двух баз как есть')
        return '\n'.join(out + notes + [''] + report)

    def config_diff(self, db_left, db_right, limit=50, offset=0,
                    mode='summary', format='text', expect=None):
        """Сводка и постраничное сравнение состава конфигураций."""
        if mode not in ('summary', 'detailed'):
            raise UserError('mode должен быть summary или detailed')
        if format not in ('text', 'json'):
            raise UserError('format должен быть text или json')
        left_alias, right_alias = self._alias(db_left), self._alias(db_right)
        conns = (self.conn(left_alias), self.conn(right_alias))
        versions = tuple(conn.execute('PRAGMA data_version').fetchone()[0] for conn in conns)
        key = conns + versions
        with compare.read_snapshots(*conns):
            meta = self._comparison_meta((left_alias, right_alias), expect)
            cached = self._config_comparison_cache if mode == 'detailed' else None
            snapshot_versions = tuple(conn.execute('PRAGMA data_version').fetchone()[0]
                                      for conn in conns)
            if cached and cached[0] == key and snapshot_versions == versions:
                summary, rows = cached[1]
            else:
                summary, rows = compare.configuration_changes(*conns, mode)
        if mode == 'detailed' and versions == tuple(
                conn.execute('PRAGMA data_version').fetchone()[0] for conn in conns):
            self._config_comparison_cache = (key, (summary, rows))

        limit, offset = page_limit(limit), page_offset(offset)
        page = rows[offset:offset + limit]
        end = offset + len(page)
        notes, incomplete = self._comparison_notes(meta)
        if format == 'json':
            env = _json_envelope(
                'config_diff', meta[left_alias],
                {'mode': mode, 'db_right': meta[right_alias], 'summary': summary, 'items': page},
                status='incomplete' if incomplete else 'ok', limits=incomplete,
                completeness={'total': len(rows), 'shown': len(page), 'offset': offset,
                              'next_offset': end if page and end < len(rows) else None})
            return json.dumps(env, ensure_ascii=False, indent=2)

        out = [f'Сравнение конфигураций: {left_alias} ↔ {right_alias}',
               f'  {left_alias}: {meta[left_alias]["path"]}',
               f'  {right_alias}: {meta[right_alias]["path"]}', *notes, '']
        for label, slot in (('Объекты', 'objects'), ('Реквизиты', 'attrs'),
                            ('Модули', 'modules'), ('Методы', 'methods'), ('СКД', 'skd')):
            out.append(f'{label}: {summary[slot]}')
        out.extend([f'Только в {left_alias}: {summary["only_left"]}',
                    f'Только в {right_alias}: {summary["only_right"]}'])
        if mode == 'summary':
            out.append(f'Объекты с изменившимся количеством модулей: {summary["changed"]}')
            out.append('Для поиска изменений содержимого используйте mode=detailed.')
            for row in page:
                out.append(f'  {row["path"]} ({row["type_ru"]}): '
                           f'модулей {row["modules_diff"]:+d}')
        else:
            out.append(f'Различий по объектам {len(rows)}, из них общих с изменениями '
                       f'{summary["changed"]}, сменили путь {summary["renamed"]}.')
            out.append('Сравнены разделы: ' + ', '.join(compare.SECTION_NAMES.values()) + '.')
            kinds = {'added': 'добавлен', 'removed': 'удалён', 'renamed': 'путь изменён',
                     'changed': 'изменён'}
            for row in page:
                path = row['path'] or '(корень)'
                if row['kind'] == 'renamed':
                    path += f' -> {row["path_right"]}'
                sections = ', '.join(f'{compare.SECTION_NAMES[section]} ({count})'
                                     for section, count in row['sections'].items())
                out.append(f'  {path} — {kinds[row["kind"]]}'
                           + (f' [{sections}]' if sections else ''))
            out.append('Подробности: compare_object(path, path_right, db_left, db_right).')
        out.append(page_note(len(rows), offset, len(page), detail=' различий по объектам'))
        return '\n'.join(out)

    def object_tree(self, path='', depth=2, db=None):
        path = self.resolve_path(path, db)
        rows = self.conn(db).execute(
            'SELECT id, parent_id, path, type_ru FROM meta_object '
            'ORDER BY ord').fetchall()
        children = {}
        ids = {}
        for oid, pid, p, ru in rows:
            children.setdefault(pid, []).append((p, ru, oid))
            ids[oid] = (p, ru)
        root_id = None
        for oid, (p, _) in ids.items():
            if p == path:
                root_id = oid
                break
        if root_id is None:
            return f'объект не найден: {path}'
        out = []

        def walk(oid, lvl):
            if lvl > depth:
                return
            for p, ru, cid in children.get(oid, []):
                out.append('  ' * lvl + f'{ru_path(p)} — {ru}')
                walk(cid, lvl + 1)

        out.append(f'{ru_path(path) or "(корень)"} — {ids[root_id][1]}')
        walk(root_id, 1)
        return '\n'.join(out)

    def find_field(self, name, limit=20, offset=0, db=None):
        like = f'%{name}%'
        like_ns = f'%{name.replace(" ", "").lower()}%'
        where = ("(a.name LIKE ? OR lower_ru(REPLACE(a.name, ' ', '')) LIKE ?)")
        params = [like, like_ns]
        limit, offset = page_limit(limit), page_offset(offset)
        total = self.count_of(
            'SELECT COUNT(*) FROM meta_attribute a '
            'JOIN meta_object o ON o.id=a.object_id '
            f'WHERE {where}', params, db)
        if not total:
            return 'ничего не найдено'
        # одно имя поля встречается у многих объектов и во многих табличных
        # частях, поэтому порядок заканчивается уникальным a.id
        rows = self.conn(db).execute(
            'SELECT o.path, a.name, a.tabular, a.type_str FROM meta_attribute a '
            'JOIN meta_object o ON o.id=a.object_id '
            f'WHERE {where} '
            'ORDER BY o.path, a.tabular, a.ord, a.id LIMIT ? OFFSET ?',
            params + [limit, offset]).fetchall()
        out = [f'{ru_path(p)} :: поле {n} ({ru_type_str(t) or "?"})' +
               (f' [табчасть {s}]' if s else '')
               for p, n, s, t in rows]
        out.append('… ' + page_note(total, offset, len(out)))
        return '\n'.join(out)

    def refs_of(self, path, direction='both', limit=30, offset=0, db=None):
        path = self.resolve_path(path, db)
        missing = self._object_missing_note(path, db)
        if missing:
            return missing
        limit, offset = page_limit(limit), page_offset(offset)
        joined = (' FROM attribute_ref r '
                  'JOIN meta_attribute a ON a.id=r.attribute_id '
                  'JOIN meta_object v ON v.id=a.object_id '
                  'JOIN meta_object t ON t.id=r.object_id ')
        # (заголовок, колонка результата, условие): обе секции листаются одним
        # offset, поэтому хвост пагинации печатается у каждой свой
        sections = []
        if direction in ('both', 'forward'):
            sections.append(('Ссылается на', 't.path',
                             'v.path=? AND t.path IS NOT NULL'))
        if direction in ('both', 'reverse'):
            sections.append(('На него ссылаются', 'v.path', 't.path=?'))
        out = []
        for title, column, cond in sections:
            where = f'WHERE {cond} '
            total = self.count_of(
                f'SELECT COUNT(DISTINCT {column}){joined}{where}', (path,), db)
            rows = self.conn(db).execute(
                f'SELECT DISTINCT {column}{joined}{where}'
                f'ORDER BY {column} LIMIT ? OFFSET ?',
                (path, limit, offset)).fetchall()
            out.append(title + ': ' + (', '.join(ru_path(r[0]) for r in rows)
                                       if rows else '—'))
            out.append('… ' + page_note(total, offset, len(rows)))
        return '\n'.join(out)

    # -- права ролей -------------------------------------------------------
    def _role_path(self, role, db=None):
        """Путь роли по имени ('ПолныеПрава') или пути ('Role/…', 'Роль.…')."""
        value = (role or '').strip()
        if not value:
            return None
        q = self.conn(db).execute
        row = q("SELECT path FROM meta_object WHERE type='Role' AND path=?",
                (self.resolve_path(value, db),)).fetchone()
        if row:
            return row[0]
        row = q("SELECT path FROM meta_object WHERE type='Role' AND name=?"
                ' ORDER BY path LIMIT 1', (value,)).fetchone()
        return row[0] if row else None

    def _role_state(self, db, role_id):
        """Строка role_rights_state роли или None — состояние не сохранено."""
        return self.conn(db).execute(
            'SELECT version, parsed, targets, rights, rls_templates, error'
            ' FROM role_rights_state WHERE role_id=?', (role_id,)).fetchone()

    def _rights_of_targets(self, db, keys):
        """{(role_id, uuid цели, sub_index, collection_uuid, флаги): [(право, значение, RLS)]}.

        Один запрос на страницу вместо запроса на цель: фильтр по двум спискам
        (роли и uuid целей) даёт надмножество нужного, а ключ отбирает ровно те
        записи, по которым сгруппирована выдача. Адресация подобъекта И флаги
        записи входят в ключ: один и тот же uuid объекта встречается в роли
        несколько раз с разными sub_index («подобъект №-K») или флагами, и это
        РАЗНЫЕ цели — слить их значит показать право дважды и занизить счётчик.
        """
        if not keys:
            return {}
        role_ids = sorted({key[0] for key in keys})
        uuids = sorted({key[1] for key in keys})
        wanted = set(keys)
        marks = ','.join('?' * len(role_ids))
        marks_uuid = ','.join('?' * len(uuids))
        out = {}
        for row in self.conn(db).execute(
                'SELECT role_id, target_uuid, sub_index, collection_uuid,'
                ' target_flags, right_uuid, value, rls_text FROM role_right'
                f' WHERE role_id IN ({marks}) AND target_uuid IN ({marks_uuid})'
                ' ORDER BY id', role_ids + uuids):
            key = tuple(row[:5])
            if key in wanted:
                out.setdefault(key, []).append(tuple(row[5:]))
        return out

    def _flag_ambiguous(self, db, where, params):
        """Ключи (uuid цели, sub_index, collection_uuid), различимые только флагами.

        Флаги записи цели хранятся дословно, а их смысл не подтверждён, поэтому
        в выдаче они появляются лишь там, где без них две цели выглядели бы
        одинаково: иначе одна и та же строка встретилась бы дважды без объяснения.
        """
        rows = self.conn(db).execute(
            'SELECT target_uuid, sub_index, collection_uuid FROM role_right'
            f' WHERE {where}'
            ' GROUP BY target_uuid, sub_index, collection_uuid'
            " HAVING COUNT(DISTINCT COALESCE(target_flags, '-')) > 1",
            params).fetchall()
        return {tuple(row) for row in rows}

    def role_rights(self, role, limit=50, offset=0, db=None, full=False,
                    format='text'):
        """Явные права роли: строка на цель (объект, его реквизит/поле или ТЧ).

        Хранятся только ЯВНЫЕ записи, поэтому цели нет в списке — значит право
        на неё ролью не задано, а не запрещено. `parsed=0` — файл прав не
        прочитан: ответ обязан сказать «данные недоступны», а не показать пустой
        список, который читается как «роли ничего не разрешено».
        full=True — не обрезать RLS-тексты (по умолчанию обрезаются до 600 симв.).
        format='json' — структурированный JSON-ответ вместо текста.
        """
        conn = self.conn(db)
        path = self._role_path(role, db)
        if not path:
            if format == 'json':
                meta = _db_meta(self, db)
                env = _json_envelope(
                    'role_rights', meta,
                    {'error': f'роль не найдена: {role}'},
                    status='error')
                return json.dumps(env, ensure_ascii=False, indent=2)
            return (f'роль не найдена: {role} (список ролей:'
                    ' find_objects(mask="", type="Role"))')
        q = conn.execute
        role_id = q('SELECT id FROM meta_object WHERE path=?', (path,)).fetchone()[0]
        state = self._role_state(db, role_id)
        out = [ru_path(path)]
        # для JSON-режима собираем состояние роли отдельно
        json_status = 'ok'
        json_limits = []
        json_completeness = {}
        if state is None:
            out.append('состояние извлечения прав этой роли не сохранено —'
                       ' список ниже может быть неполным')
            json_status = 'incomplete'
            json_limits.append('состояние извлечения прав не сохранено')
        else:
            version, parsed, targets, rights_count, templates, error = state
            out[0] += (f': формат версии {version or "?"}, целей {targets},'
                       f' явных записей прав {rights_count}, шаблонов RLS {templates}')
            json_completeness['targets_total'] = targets
            json_completeness['rights_total'] = rights_count
            json_completeness['rls_templates'] = templates
            if not parsed:
                out.append(f'данные недоступны: {error or "причина не сохранена"}'
                           ' — это НЕ «права не заданы»: файл прав не прочитан')
                if format == 'json':
                    meta = _db_meta(self, db)
                    env = _json_envelope(
                        'role_rights', meta,
                        {'targets': [], 'error': error or 'причина не сохранена',
                         'role': ru_path(path)},
                        status='incomplete',
                        completeness=json_completeness,
                        limits=['данные недоступны: файл прав не прочитан'])
                    return json.dumps(env, ensure_ascii=False, indent=2)
                return '\n'.join(out)
            if not rights_count:
                out.append('явных записей прав нет: права роли не заданы'
                           ' (факт конфигурации, а не сбой извлечения)')
                if format == 'json':
                    meta = _db_meta(self, db)
                    env = _json_envelope(
                        'role_rights', meta,
                        {'targets': [], 'role': ru_path(path)},
                        status='ok', completeness=json_completeness)
                    return json.dumps(env, ensure_ascii=False, indent=2)
                return '\n'.join(out)
            if templates:
                names = [r[0] for r in q(
                    'SELECT name FROM role_rls_template WHERE role_id=?'
                    ' ORDER BY ord', (role_id,)) if r[0]]
                out.append('Шаблоны RLS: ' + ', '.join(names) +
                           ' (тексты — sql: SELECT name, text FROM'
                           f' role_rls_template WHERE role_id={role_id})')
        out.append(RIGHTS_NOTE)
        limit, offset = page_limit(limit), page_offset(offset)
        groups = (
            'SELECT r.target_uuid, o.path, a.name, a.tabular, t.name,'
            ' r.sub_index, r.collection_uuid, r.target_flags, COUNT(*)'
            ' FROM role_right r'
            ' LEFT JOIN meta_object o ON o.id=r.target_object_id'
            ' LEFT JOIN meta_attribute a ON a.id=r.target_attr_id'
            ' LEFT JOIN meta_tabular t ON t.id=r.target_tabular_id'
            ' WHERE r.role_id=?'
            ' GROUP BY r.target_uuid, r.target_object_id, r.target_attr_id,'
            ' r.target_tabular_id, r.sub_index, r.collection_uuid, r.target_flags'
            ' ORDER BY o.path IS NULL, o.path, t.name, a.tabular, a.name,'
            ' r.sub_index, r.target_uuid, r.target_flags')
        total = self.count_of(f'SELECT COUNT(*) FROM ({groups})', (role_id,), db)
        # счётчики категорий целей — для итоговой строки
        stats = q(
            'SELECT COUNT(*),'
            ' SUM(CASE WHEN obj_id IS NOT NULL THEN 1 ELSE 0 END),'
            ' SUM(CASE WHEN target_uuid=? THEN 1 ELSE 0 END),'
            ' SUM(CASE WHEN sub_index IS NOT NULL THEN 1 ELSE 0 END)'
            ' FROM ('
            '  SELECT r.target_uuid, r.sub_index, MAX(o.id) as obj_id'
            '  FROM role_right r'
            '  LEFT JOIN meta_object o ON o.id=r.target_object_id'
            '  WHERE r.role_id=?'
            '  GROUP BY r.target_uuid, r.target_object_id, r.target_attr_id,'
            '  r.target_tabular_id, r.sub_index, r.collection_uuid, r.target_flags'
            ')',
            [DE29_MARKER, role_id]).fetchone()
        rls_stats = q(
            'SELECT COUNT(*),'
            ' SUM(CASE WHEN length(rls_text)>? THEN 1 ELSE 0 END)'
            ' FROM role_right WHERE role_id=? AND rls_text IS NOT NULL',
            [RLS_TEXT_LIMIT, role_id]).fetchone()
        rows = q(groups + ' LIMIT ? OFFSET ?',
                 [role_id, limit, offset]).fetchall()
        dup = self._flag_ambiguous(db, 'role_id=?', [role_id])
        by_target = self._rights_of_targets(
            db, [(role_id, r[0], r[5], r[6], r[7]) for r in rows])
        # для JSON: собираем данные по целям
        json_targets = []
        for (target_uuid, obj_path, attr_name, attr_tabular, tab_name,
             sub_index, collection_uuid, flags, count) in rows:
            rights = by_target.get((role_id, target_uuid, sub_index,
                                    collection_uuid, flags), [])
            label = _target_label(
                obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                sub_index, collection_uuid,
                flags if (target_uuid, sub_index, collection_uuid) in dup
                else None)
            out.append(f'{label} — записей {count}: ' + _right_labels(rights))
            out.extend(_rls_lines(rights, full=full))
            # JSON-представление цели
            json_rights = []
            for right_uuid, value, rls in rights:
                rls_text = rls or None
                if rls_text and not full and len(rls_text) > RLS_TEXT_LIMIT:
                    rls_text = rls_text[:RLS_TEXT_LIMIT] + '… (обрезано)'
                json_rights.append({
                    'right_uuid': right_uuid,
                    'value': value,
                    'rls_text': rls_text,
                })
            json_targets.append({
                'target': label,
                'target_uuid': target_uuid,
                'rights_count': count,
                'rights': json_rights,
            })
        t_total, t_resolved, t_de29, t_sub = stats
        t_unresolved = t_total - (t_resolved or 0)
        rls_total, rls_trunc = rls_stats
        tail = (f'— всего найдено {t_total} (целей): разрешено {t_resolved or 0},'
                f' не распознано {t_unresolved}')
        if t_de29:
            tail += f' (из них маркер de29c81d: {t_de29})'
        if t_sub:
            tail += f', подобъекты: {t_sub}'
        tail += f'; RLS: всего {rls_total or 0}'
        if rls_trunc:
            tail += f', обрезано {rls_trunc}'
            if not full:
                tail += ' (передайте full=True для полного текста)'
        tail += f'; показано {offset + 1}–{offset + len(rows)}'
        if offset + len(rows) < t_total:
            tail += (f'; есть ещё {t_total - offset - len(rows)}'
                     f' — следующий вызов с offset={offset + len(rows)}')
        else:
            tail += '; это все результаты'
        out.append(tail)
        if format == 'json':
            json_completeness.update({
                'total': t_total,
                'shown': len(rows),
                'resolved': t_resolved or 0,
                'unresolved': t_unresolved,
                'de29_marker': t_de29 or 0,
                'subobjects': t_sub or 0,
                'rls_total': rls_total or 0,
                'rls_truncated': rls_trunc or 0,
            })
            if rls_trunc and not full:
                json_limits.append(
                    'RLS-тексты обрезаны до 600 симв.; передайте full=True')
            if offset + len(rows) < t_total:
                json_limits.append(
                    f'страница {offset + 1}–{offset + len(rows)} из {t_total};'
                    f' следующий offset={offset + len(rows)}')
            meta = _db_meta(self, db)
            env = _json_envelope(
                'role_rights', meta,
                {'role': ru_path(path), 'targets': json_targets},
                status=json_status,
                completeness=json_completeness,
                limits=json_limits)
            return json.dumps(env, ensure_ascii=False, indent=2)
        return '\n'.join(out)

    def object_rights(self, path, role=None, limit=50, offset=0, db=None,
                      full=False, format='text'):
        """Явные права ролей на объект, его реквизиты/поля ТЧ и табличные части.

        У права на подобъект `target_object_id` — объект-владелец, поэтому одно
        условие охватывает и сам объект, и его поля: «кто работает с этим
        справочником» видно одним запросом. Роли с `parsed=0` в список не
        попадают (их файл прав не прочитан) — ответ обязан назвать их число,
        иначе пустой список читается как «доступ запрещён всем».
        full=True — не обрезать RLS-тексты и не ограничивать число целей на роль.
        format='json' — структурированный JSON-ответ вместо текста.
        """
        conn = self.conn(db)
        path = self.resolve_path(path, db)
        q = conn.execute
        row = q('SELECT id, path FROM meta_object WHERE path=?', (path,)).fetchone()
        if not row:
            if format == 'json':
                meta = _db_meta(self, db)
                env = _json_envelope(
                    'object_rights', meta,
                    {'error': f'объект не найден: {path}'},
                    status='error')
                return json.dumps(env, ensure_ascii=False, indent=2)
            return f'объект не найден: {path}'
        oid, path = row
        out = [ru_path(path)]
        where = ' WHERE r.target_object_id=?'
        params = [oid]
        only_role = None
        role_path = None
        if role:
            role_path = self._role_path(role, db)
            if not role_path:
                if format == 'json':
                    meta = _db_meta(self, db)
                    env = _json_envelope(
                        'object_rights', meta,
                        {'error': f'роль не найдена: {role}'},
                        status='error')
                    return json.dumps(env, ensure_ascii=False, indent=2)
                return f'роль не найдена: {role}'
            only_role = q('SELECT id FROM meta_object WHERE path=?',
                          (role_path,)).fetchone()[0]
            where += ' AND r.role_id=?'
            params.append(only_role)
        limit, offset = page_limit(limit), page_offset(offset)
        total = self.count_of(
            'SELECT COUNT(DISTINCT r.role_id) FROM role_right r' + where,
            params, db)
        role_rows = q(
            'SELECT DISTINCT r.role_id, ro.path FROM role_right r'
            ' JOIN meta_object ro ON ro.id=r.role_id' + where +
            ' ORDER BY ro.path LIMIT ? OFFSET ?',
            params + [limit, offset]).fetchall()
        if not role_rows:
            tail = (f' у роли {ru_path(role_path)}' if role_path
                    else ' ни у одной роли')
            out.append('явных записей прав на этот объект нет' + tail)
        by_role = {}
        ids = [rid for rid, _ in role_rows]
        if ids:
            marks = ','.join('?' * len(ids))
            for row in q(
                    'SELECT r.role_id, r.target_uuid, o.path, a.name, a.tabular,'
                    ' t.name, r.sub_index, r.collection_uuid, r.target_flags,'
                    ' r.right_uuid, r.value, r.rls_text'
                    ' FROM role_right r'
                    ' LEFT JOIN meta_object o ON o.id=r.target_object_id'
                    ' LEFT JOIN meta_attribute a ON a.id=r.target_attr_id'
                    ' LEFT JOIN meta_tabular t ON t.id=r.target_tabular_id'
                    f' WHERE r.target_object_id=? AND r.role_id IN ({marks})'
                    ' ORDER BY r.role_id, o.path, t.name, a.tabular, a.name,'
                    ' r.sub_index, r.target_uuid, r.target_flags, r.id',
                    [oid] + ids):
                by_role.setdefault(row[0], []).append(row[1:])
        dup = self._flag_ambiguous(db, 'target_object_id=?', [oid])
        out.append(RIGHTS_NOTE)
        cap = None if (only_role or full) else TARGETS_PER_ROLE
        # для JSON: собираем данные по ролям
        json_roles = []
        for rid, rpath in role_rows:
            targets = []
            index = {}
            for (target_uuid, obj_path, attr_name, attr_tabular, tab_name,
                 sub_index, collection_uuid, flags, right, value,
                 rls) in by_role.get(rid, ()):
                # тот же uuid объекта с иным sub_index или флагами — другая цель
                key = (target_uuid, sub_index, collection_uuid, flags)
                if key not in index:
                    index[key] = len(targets)
                    targets.append([_target_label(
                        obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                        sub_index, collection_uuid,
                        flags if (target_uuid, sub_index,
                                  collection_uuid) in dup else None), []])
                targets[index[key]][1].append((right, value, rls))
            shown = targets if cap is None else targets[:cap]
            body = '; '.join(f'{label} ({len(rights)}) — {_right_labels(rights)}'
                             for label, rights in shown)
            line = f'{ru_path(rpath)}: ' + (body or '—')
            if cap is not None and len(targets) > cap:
                line += f'; … и ещё {len(targets) - cap} целей'
            out.append(line)
            for _label, rights in shown:
                out.extend(_rls_lines(rights, full=full))
            # JSON-представление роли
            json_rights = []
            for lbl, rights_list in targets:
                for right_uuid, value, rls in rights_list:
                    rls_text = rls or None
                    if rls_text and not full and len(rls_text) > RLS_TEXT_LIMIT:
                        rls_text = rls_text[:RLS_TEXT_LIMIT] + '… (обрезано)'
                    json_rights.append({
                        'target': lbl,
                        'right_uuid': right_uuid,
                        'value': value,
                        'rls_text': rls_text,
                    })
            json_roles.append({
                'role': ru_path(rpath),
                'targets_count': len(targets),
                'rights': json_rights,
            })
        bad = q('SELECT COUNT(*) FROM role_rights_state WHERE parsed=0').fetchone()[0]
        json_unreadable = 0
        json_limits = []
        if bad:
            roles_total = q("SELECT COUNT(*) FROM meta_object WHERE type='Role'"
                            ).fetchone()[0]
            bad_names = [ru_path(r[0]) for r in q(
                "SELECT ro.path FROM role_rights_state rrs"
                " JOIN meta_object ro ON ro.id=rrs.role_id"
                " WHERE rrs.parsed=0 ORDER BY ro.path LIMIT 5").fetchall()]
            tail = (f'у {bad} из {roles_total} ролей права недоступны (файл прав не'
                    ' прочитан, причина в role_rights_state.error) — их нет'
                    ' в списке не потому, что они ничего не разрешают')
            if bad_names:
                tail += '; первые: ' + ', '.join(bad_names)
                if bad > 5:
                    tail += f' (и ещё {bad - 5})'
            out.append(tail)
            json_unreadable = bad
            json_limits.append(
                f'у {bad} из {roles_total} ролей права недоступны')
        # счётчики целей этого объекта (разрешённые / не распознанные)
        tgt_stats = q(
            'SELECT COUNT(*), SUM(CASE WHEN obj_id IS NOT NULL THEN 1 ELSE 0 END)'
            ' FROM ('
            ' SELECT MAX(o.id) as obj_id'
            ' FROM role_right r'
            ' LEFT JOIN meta_object o ON o.id=r.target_object_id' + where +
            ' GROUP BY r.target_uuid, r.sub_index, r.collection_uuid,'
            ' r.target_flags)',
            params).fetchone()
        t_total, t_resolved = tgt_stats
        t_unresolved = t_total - (t_resolved or 0)
        tail = (f'— всего найдено {total} (ролей);'
                f' целей: {t_total} (разрешено {t_resolved or 0}'
                f', не распознано {t_unresolved})')
        tail += f'; показано {offset + 1}–{offset + len(role_rows)}'
        if offset + len(role_rows) < total:
            tail += (f'; есть ещё {total - offset - len(role_rows)}'
                     f' — следующий вызов с offset={offset + len(role_rows)}')
        else:
            tail += '; это все результаты'
        out.append(tail)
        if format == 'json':
            completeness = {
                'total_roles': total,
                'shown_roles': len(role_rows),
                'targets_total': t_total,
                'targets_resolved': t_resolved or 0,
                'targets_unresolved': t_unresolved,
                'unreadable_roles': json_unreadable,
            }
            if offset + len(role_rows) < total:
                json_limits.append(
                    f'страница {offset + 1}–{offset + len(role_rows)} из'
                    f' {total}; следующий offset={offset + len(role_rows)}')
            meta = _db_meta(self, db)
            env = _json_envelope(
                'object_rights', meta,
                {'object': ru_path(path), 'roles': json_roles},
                status='ok',
                completeness=completeness,
                limits=json_limits)
            return json.dumps(env, ensure_ascii=False, indent=2)
        return '\n'.join(out)

    def effective_rights(self, roles, path=None, limit=50, offset=0, db=None,
                         full=False, format='text'):
        """Сводные права НЕСКОЛЬКИХ ролей: одна строка на (цель, право), роли-источники.

        Группирует записи role_right по цели и виду права, собирая список ролей,
        которые несут это право. Хранение РАЗРЕЖЕННОЕ: отсутствие записи значит
        «право не задано», а не «запрещено». Роли с parsed=0 (файл прав не
        прочитан) считаются неполнотой входных данных.
        full=True — не обрезать RLS-тексты (по умолчанию обрезаются до 600 симв.).
        format='json' — структурированный JSON-ответ вместо текста.
        """
        if not isinstance(roles, (list, tuple)) or not roles:
            if format == 'json':
                meta = _db_meta(self, db)
                env = _json_envelope(
                    'effective_rights', meta,
                    {'error': 'roles: требуется непустой список имён ролей'},
                    status='error')
                return json.dumps(env, ensure_ascii=False, indent=2)
            return 'roles: требуется непустой список имён ролей'
        conn = self.conn(db)
        q = conn.execute
        # валидация ролей: находим role_id, помечаем ненайденные и непрочитанные
        role_ids = []
        role_paths = {}  # role_id -> path
        missing = []
        unreadable = []
        for role in roles:
            rpath = self._role_path(role, db)
            if not rpath:
                missing.append(role)
                continue
            rid = q('SELECT id FROM meta_object WHERE path=?', (rpath,)).fetchone()
            if not rid:
                missing.append(role)
                continue
            rid = rid[0]
            role_ids.append(rid)
            role_paths[rid] = rpath
            state = self._role_state(db, rid)
            if state is not None and not state[1]:  # parsed=0
                unreadable.append(rpath)
        if not role_ids:
            tail = f'; не найдено ролей: {", ".join(missing)}' if missing else ''
            if format == 'json':
                meta = _db_meta(self, db)
                env = _json_envelope(
                    'effective_rights', meta,
                    {'error': f'ни одна роль не найдена{tail}',
                     'missing_roles': missing},
                    status='error')
                return json.dumps(env, ensure_ascii=False, indent=2)
            return f'ни одна роль не найдена{tail}'
        # фильтр по объекту, если path задан
        where = ''
        params = []
        target_oid = None
        if path:
            path = self.resolve_path(path, db)
            row = q('SELECT id FROM meta_object WHERE path=?', (path,)).fetchone()
            if not row:
                if format == 'json':
                    meta = _db_meta(self, db)
                    env = _json_envelope(
                        'effective_rights', meta,
                        {'error': f'объект не найден: {path}'},
                        status='error')
                    return json.dumps(env, ensure_ascii=False, indent=2)
                return f'объект не найден: {path}'
            target_oid = row[0]
            where = ' WHERE r.target_object_id=?'
            params.append(target_oid)
        marks = ','.join('?' * len(role_ids))
        limit, offset = page_limit(limit), page_offset(offset)
        # группировка: (target, right_uuid, value) -> список role_id
        # пагинация по уникальным (target, right_uuid) группам
        groups_sql = (
            'SELECT r.target_uuid, r.target_object_id, r.target_attr_id,'
            ' r.target_tabular_id, r.sub_index, r.collection_uuid,'
            ' r.right_uuid, r.value, r.rls_text, r.role_id'
            ' FROM role_right r' + where +
            (' AND' if where else ' WHERE') +
            f' r.role_id IN ({marks})'
            ' ORDER BY r.target_object_id IS NULL, r.target_uuid, r.right_uuid,'
            ' r.role_id')
        rows = q(groups_sql, params + role_ids).fetchall()
        # группировка по (target, right_uuid, value)
        grouped = {}  # key -> {'role_ids': set, 'rls_texts': list}
        for row in rows:
            target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                sub_index, collection_uuid, right_uuid, value, rls_text, role_id = row
            key = (target_uuid, target_object_id, target_attr_id,
                   target_tabular_id, sub_index, collection_uuid, right_uuid, value)
            if key not in grouped:
                grouped[key] = {'role_ids': set(), 'rls_texts': []}
            grouped[key]['role_ids'].add(role_id)
            if rls_text:
                grouped[key]['rls_texts'].append((right_uuid, value, rls_text))
        # пагинация по уникальным (target, right_uuid) — но grouped уже по (target, right, value)
        # для простоты пагинируем по ключам grouped
        all_keys = sorted(grouped.keys())
        total = len(all_keys)
        page_keys = all_keys[offset:offset + limit]
        # разрешение целей: уникальные (target_object_id, target_attr_id, target_tabular_id)
        target_keys = {(k[1], k[2], k[3]) for k in page_keys}
        # запрашиваем имена построчно — target_keys мало (размер страницы)
        target_labels = {}
        for oid, aid, tid in target_keys:
            obj_path = attr_name = attr_tabular = tab_name = None
            if oid is not None:
                r = q('SELECT path FROM meta_object WHERE id=?', (oid,)).fetchone()
                if r:
                    obj_path = r[0]
            if aid is not None:
                r = q('SELECT name, tabular FROM meta_attribute WHERE id=?', (aid,)).fetchone()
                if r:
                    attr_name, attr_tabular = r
            if tid is not None:
                r = q('SELECT name FROM meta_tabular WHERE id=?', (tid,)).fetchone()
                if r:
                    tab_name = r[0]
            target_labels[(oid, aid, tid)] = (obj_path, attr_name, attr_tabular, tab_name)
        # разрешение ролей
        role_labels = {}
        if role_ids:
            marks_r = ','.join('?' * len(role_ids))
            for r in q(f'SELECT id, path FROM meta_object WHERE id IN ({marks_r})', role_ids):
                role_labels[r[0]] = r[1]
        # форматирование
        out = []
        header = 'Сводные права'
        if path:
            header += f' на {ru_path(path)}'
        header += f': ролей запрошено {len(roles)}, найдено {len(role_ids)}'
        if missing:
            header += f'; не найдено: {", ".join(missing)}'
        out.append(header)
        out.append(RIGHTS_NOTE)
        # для JSON: собираем записи
        json_entries = []
        for key in page_keys:
            target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                sub_index, collection_uuid, right_uuid, value = key
            info = grouped[key]
            obj_path, attr_name, attr_tabular, tab_name = target_labels.get(
                (target_object_id, target_attr_id, target_tabular_id),
                (None, None, None, None))
            label = _target_label(
                obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                sub_index, collection_uuid)
            role_names = sorted(ru_path(role_labels.get(rid, f'role_id={rid}'))
                                for rid in info['role_ids'])
            out.append(f'{label} — право {right_uuid[:RIGHT_UUID_PREFIX]}={value}'
                       f' — роли: {", ".join(role_names)}')
            # RLS
            if info['rls_texts']:
                out.extend(_rls_lines(info['rls_texts'], full=full))
            # JSON-представление записи
            rls_texts = []
            for _right, _val, rls in info['rls_texts']:
                text = ' '.join(str(rls).split())
                if not full and len(text) > RLS_TEXT_LIMIT:
                    text = text[:RLS_TEXT_LIMIT] + '… (обрезано)'
                rls_texts.append(text)
            json_entries.append({
                'target': label,
                'target_uuid': target_uuid,
                'right_uuid': right_uuid,
                'value': value,
                'role_ids': sorted(ru_path(role_labels.get(rid, f'role_id={rid}'))
                                   for rid in info['role_ids']),
                'rls_texts': rls_texts or None,
            })
        # неполнота
        tail = (f'— всего целей {total}; показано {offset + 1}–{offset + len(page_keys)}')
        if offset + len(page_keys) < total:
            tail += (f'; есть ещё {total - offset - len(page_keys)}'
                     f' — следующий вызов с offset={offset + len(page_keys)}')
        else:
            tail += '; это все результаты'
        tail += (f'; непрочитанных ролей: {len(unreadable)}'
                 f' (из {len(roles)} запрошенных)')
        tail += '; вывод неполон: возможны динамические проверки (ПривилегированныйРежим, ПравоДоступа)'
        out.append(tail)
        if format == 'json':
            json_limits = []
            json_limits.append(
                'вывод неполон: возможны динамические проверки'
                ' (ПривилегированныйРежим, ПравоДоступа)')
            if offset + len(page_keys) < total:
                json_limits.append(
                    f'страница {offset + 1}–{offset + len(page_keys)} из'
                    f' {total}; следующий offset={offset + len(page_keys)}')
            completeness = {
                'total_entries': total,
                'shown_entries': len(page_keys),
                'roles_requested': len(roles),
                'roles_found': len(role_ids),
                'roles_missing': len(missing),
                'roles_unreadable': len(unreadable),
            }
            meta = _db_meta(self, db)
            status = 'ok'
            if missing or unreadable:
                status = 'incomplete'
            env = _json_envelope(
                'effective_rights', meta,
                {'object': ru_path(path) if path else None,
                 'entries': json_entries},
                status=status,
                completeness=completeness,
                limits=json_limits)
            return json.dumps(env, ensure_ascii=False, indent=2)
        return '\n'.join(out)

    def role_diff(self, roles_a, roles_b, limit=50, offset=0, db=None, full=False):
        """Сравнение двух наборов ролей: какие (цель, право) есть только в A, только в B, общие.

        Полезно для вопросов «что потеряем, если сузить набор ролей?» и «что
        добавляет роль-расширение?». Права внутри набора объединяются (как в
        effective_rights); разность — по ключам (target, right_uuid, value).
        Хранение РАЗРЕЖЕННОЕ: отсутствие записи значит «право не задано».
        full=True — не обрезать RLS-тексты (по умолчанию обрезаются до 600 симв.).
        """
        if not isinstance(roles_a, (list, tuple)) or not roles_a:
            return 'roles_a: требуется непустой список имён ролей'
        if not isinstance(roles_b, (list, tuple)) or not roles_b:
            return 'roles_b: требуется непустой список имён ролей'
        conn = self.conn(db)
        q = conn.execute

        def _collect_rights(role_names):
            """Собрать {(target_key, right_uuid, value): {'rls_texts': [...]}} для набора ролей."""
            role_ids = []
            missing = []
            for role in role_names:
                rpath = self._role_path(role, db)
                if not rpath:
                    missing.append(role)
                    continue
                rid = q('SELECT id FROM meta_object WHERE path=?', (rpath,)).fetchone()
                if not rid:
                    missing.append(role)
                    continue
                role_ids.append(rid[0])
            rights = {}
            if role_ids:
                marks = ','.join('?' * len(role_ids))
                rows = q(
                    'SELECT r.target_uuid, r.target_object_id, r.target_attr_id,'
                    ' r.target_tabular_id, r.sub_index, r.collection_uuid,'
                    ' r.right_uuid, r.value, r.rls_text'
                    ' FROM role_right r'
                    ' WHERE r.role_id IN (' + marks + ')'
                    ' ORDER BY r.target_object_id IS NULL, r.target_uuid, r.right_uuid',
                    role_ids).fetchall()
                for row in rows:
                    target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                        sub_index, collection_uuid, right_uuid, value, rls_text = row
                    key = (target_uuid, target_object_id, target_attr_id,
                           target_tabular_id, sub_index, collection_uuid, right_uuid, value)
                    if key not in rights:
                        rights[key] = []
                    if rls_text:
                        rights[key].append((right_uuid, value, rls_text))
            return rights, role_ids, missing

        rights_a, ids_a, missing_a = _collect_rights(roles_a)
        rights_b, ids_b, missing_b = _collect_rights(roles_b)
        if not ids_a and not ids_b:
            parts = []
            if missing_a:
                parts.append(f'roles_a не найдено: {", ".join(missing_a)}')
            if missing_b:
                parts.append(f'roles_b не найдено: {", ".join(missing_b)}')
            return 'ни одна роль не найдена' + ('; ' + '; '.join(parts) if parts else '')

        keys_a = set(rights_a.keys())
        keys_b = set(rights_b.keys())
        only_a = sorted(keys_a - keys_b)
        only_b = sorted(keys_b - keys_a)
        common_count = len(keys_a & keys_b)

        # пагинация: сначала only_a, потом only_b
        all_diff = only_a + only_b
        limit, offset = page_limit(limit), page_offset(offset)
        total = len(all_diff)
        page_items = all_diff[offset:offset + limit]

        # разрешение целей для записей на странице
        target_keys = {(k[1], k[2], k[3]) for k in page_items}
        target_labels = {}
        for oid, aid, tid in target_keys:
            obj_path = attr_name = attr_tabular = tab_name = None
            if oid is not None:
                r = q('SELECT path FROM meta_object WHERE id=?', (oid,)).fetchone()
                if r:
                    obj_path = r[0]
            if aid is not None:
                r = q('SELECT name, tabular FROM meta_attribute WHERE id=?', (aid,)).fetchone()
                if r:
                    attr_name, attr_tabular = r
            if tid is not None:
                r = q('SELECT name FROM meta_tabular WHERE id=?', (tid,)).fetchone()
                if r:
                    tab_name = r[0]
            target_labels[(oid, aid, tid)] = (obj_path, attr_name, attr_tabular, tab_name)

        # форматирование
        out = []
        out.append(f'Сравнение ролей: A ({len(roles_a)} ролей) vs B ({len(roles_b)} ролей)')
        miss_parts = []
        if missing_a:
            miss_parts.append(f'A не найдено: {", ".join(missing_a)}')
        if missing_b:
            miss_parts.append(f'B не найдено: {", ".join(missing_b)}')
        if miss_parts:
            out.append('; '.join(miss_parts))
        out.append(RIGHTS_NOTE)

        # определить, какие записи на странице из only_a, какие из only_b
        only_a_set = set(only_a)
        section_a_count = len(only_a)
        section_b_count = len(only_b)
        # какие индексы на странице попадают в only_a (0..section_a_count-1) и only_b
        page_a = [k for k in page_items if k in only_a_set]
        page_b = [k for k in page_items if k not in only_a_set]

        if page_a:
            out.append(f'Только в A ({section_a_count} записей):')
            for key in page_a:
                target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                    sub_index, collection_uuid, right_uuid, value = key
                info = target_labels.get(
                    (target_object_id, target_attr_id, target_tabular_id),
                    (None, None, None, None))
                obj_path, attr_name, attr_tabular, tab_name = info
                label = _target_label(
                    obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                    sub_index, collection_uuid)
                out.append(f'{label} — право {right_uuid[:RIGHT_UUID_PREFIX]}={value}')
                rls = rights_a.get(key, [])
                if rls:
                    out.extend(_rls_lines(rls, full=full))

        if page_b:
            out.append(f'Только в B ({section_b_count} записей):')
            for key in page_b:
                target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                    sub_index, collection_uuid, right_uuid, value = key
                info = target_labels.get(
                    (target_object_id, target_attr_id, target_tabular_id),
                    (None, None, None, None))
                obj_path, attr_name, attr_tabular, tab_name = info
                label = _target_label(
                    obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                    sub_index, collection_uuid)
                out.append(f'{label} — право {right_uuid[:RIGHT_UUID_PREFIX]}={value}')
                rls = rights_b.get(key, [])
                if rls:
                    out.extend(_rls_lines(rls, full=full))

        out.append(f'Общие: {common_count} записей')

        # итоговая строка
        shown_start = offset + 1 if total else 0
        shown_end = offset + len(page_items)
        tail = (f'— только в A: {section_a_count}; только в B: {section_b_count};'
                f' общих: {common_count}')
        if total:
            tail += f'; показано {shown_start}–{shown_end}'
            if shown_end < total:
                tail += (f' — следующий вызов с offset={shown_end}')
            else:
                tail += '; это все результаты'
        else:
            tail += '; наборы идентичны'
        out.append(tail)
        return '\n'.join(out)

    def role_impact(self, role=None, roles_before=None, roles_after=None,
                    path=None, limit=50, offset=0, db=None, full=False,
                    format='text'):
        """Анализ влияния изменения прав ролей на конфигурацию.

        Показывает, какие объекты, методы и СКД-запросы теряют право при сужении
        или исключении роли. Два режима:
          - role=<имя>: все цели одной роли;
          - roles_before/roles_after: разность двух наборов (цели, которые есть
            в before, но нет в after).
        Для каждой потерянной цели ищет методы, обращающиеся к объекту (LIKE по
        тексту модуля — эвристика), СКД-запросы, использующие объект, и
        программные проверки ПравоДоступа (эвристика).

        Слои: статические права платформы (role_right), RLS (текст + шаблоны),
        программные проверки (эвристика), видимость интерфейса (формы/команды —
        вне анализа). Границы: привилегированный режим не извлекается;
        динамические вызовы через Вычислить/Выполнить не учтены; состав ролей
        профиля пользователя на стороне ИБ; RLS-шаблоны не выполняются.
        full=True — не обрезать RLS-тексты.
        """
        # валидация входных параметров
        has_single = role is not None
        has_pair = (roles_before is not None) or (roles_after is not None)
        if has_single and has_pair:
            return 'укажите либо role, либо roles_before + roles_after, не оба'
        if not has_single and not has_pair:
            return 'требуется role или roles_before + roles_after'
        if has_pair:
            if not isinstance(roles_before, (list, tuple)) or not roles_before:
                return 'roles_before: требуется непустой список имён ролей'
            if not isinstance(roles_after, (list, tuple)) or not roles_after:
                return 'roles_after: требуется непустой список имён ролей'

        conn = self.conn(db)
        q = conn.execute
        limit, offset = page_limit(limit), page_offset(offset)

        # --- сбор целей -------------------------------------------------------
        if has_single:
            # одна роль: все её цели
            rpath = self._role_path(role, db)
            if not rpath:
                return f'роль не найдена: {role}'
            rid_row = q('SELECT id FROM meta_object WHERE path=?', (rpath,)).fetchone()
            if not rid_row:
                return f'роль не найдена: {role}'
            role_id = rid_row[0]
            rows = q(
                'SELECT r.target_uuid, r.target_object_id, r.target_attr_id,'
                ' r.target_tabular_id, r.sub_index, r.collection_uuid,'
                ' r.right_uuid, r.value, r.rls_text'
                ' FROM role_right r'
                ' WHERE r.role_id=?'
                ' ORDER BY r.target_object_id IS NULL, r.target_uuid, r.right_uuid',
                (role_id,)).fetchall()
            # группировка по цели: {target_key: [(right_uuid, value, rls_text)]}
            targets = {}
            for row in rows:
                target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                    sub_index, collection_uuid, right_uuid, value, rls_text = row
                tkey = (target_uuid, target_object_id, target_attr_id,
                        target_tabular_id, sub_index, collection_uuid)
                if tkey not in targets:
                    targets[tkey] = []
                targets[tkey].append((right_uuid, value, rls_text))
            header_label = f'роль {ru_path(rpath)}'
        else:
            # два набора: разность целей
            def _collect_target_keys(role_names):
                """{target_key: set()} для набора ролей."""
                role_ids = []
                missing = []
                for rn in role_names:
                    rp = self._role_path(rn, db)
                    if not rp:
                        missing.append(rn)
                        continue
                    rid = q('SELECT id FROM meta_object WHERE path=?', (rp,)).fetchone()
                    if not rid:
                        missing.append(rn)
                        continue
                    role_ids.append(rid[0])
                keys = set()
                if role_ids:
                    marks = ','.join('?' * len(role_ids))
                    for row in q(
                        'SELECT r.target_uuid, r.target_object_id, r.target_attr_id,'
                        ' r.target_tabular_id, r.sub_index, r.collection_uuid'
                        ' FROM role_right r'
                        ' WHERE r.role_id IN (' + marks + ')',
                        role_ids).fetchall():
                        keys.add(row)
                return keys, missing
            keys_before, missing_before = _collect_target_keys(roles_before)
            keys_after, missing_after = _collect_target_keys(roles_after)
            lost_keys = keys_before - keys_after
            if not lost_keys and not missing_before and not missing_after:
                return 'наборы идентичны: потерь нет'
            # для потерянных целей нужны права — соберём их
            targets = {}
            if lost_keys:
                # получаем все права для потерянных целей из roles_before
                for tkey in lost_keys:
                    target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                        sub_index, collection_uuid = tkey
                    # ищем записи role_right с этими параметрами цели и ролями из before
                    cond_parts = []
                    params = []
                    for rn in roles_before:
                        rp = self._role_path(rn, db)
                        if rp:
                            rid = q('SELECT id FROM meta_object WHERE path=?', (rp,)).fetchone()
                            if rid:
                                cond_parts.append('r.role_id=?')
                                params.append(rid[0])
                    if cond_parts:
                        where = ('r.target_uuid=? AND r.target_object_id IS ? AND '
                                 'r.target_attr_id IS ? AND r.target_tabular_id IS ? AND '
                                 'r.sub_index IS ? AND r.collection_uuid IS ? AND ('
                                 + ' OR '.join(cond_parts) + ')')
                        params = [target_uuid, target_object_id, target_attr_id,
                                  target_tabular_id, sub_index, collection_uuid] + params
                        for row in q(
                            'SELECT r.right_uuid, r.value, r.rls_text'
                            ' FROM role_right r WHERE ' + where,
                            params).fetchall():
                            if tkey not in targets:
                                targets[tkey] = []
                            targets[tkey].append(row)
            header_label = (f'наборы: before ({len(roles_before)}) vs after'
                            f' ({len(roles_after)})')

        if not targets:
            return f'потерянных целей не найдено ({header_label})'

        # --- фильтр по path ---------------------------------------------------
        if path:
            resolved = self.resolve_path(path, db)
            filtered = {}
            for tkey, rights in targets.items():
                _tuuid, oid, _aid, _tid, _si, _cu = tkey
                if oid is not None:
                    r = q('SELECT path FROM meta_object WHERE id=?', (oid,)).fetchone()
                    if r and r[0] == resolved:
                        filtered[tkey] = rights
            targets = filtered
            if not targets:
                return f'потерянных целей на объекте {ru_path(resolved)} не найдено'

        # --- пагинация --------------------------------------------------------
        all_keys = sorted(targets.keys())
        total = len(all_keys)
        page_keys = all_keys[offset:offset + limit]

        # --- разрешение имён целей --------------------------------------------
        target_keys = {(k[1], k[2], k[3]) for k in page_keys}
        target_labels = {}
        for oid, aid, tid in target_keys:
            obj_path = attr_name = attr_tabular = tab_name = None
            if oid is not None:
                r = q('SELECT path FROM meta_object WHERE id=?', (oid,)).fetchone()
                if r:
                    obj_path = r[0]
            if aid is not None:
                r = q('SELECT name, tabular FROM meta_attribute WHERE id=?', (aid,)).fetchone()
                if r:
                    attr_name, attr_tabular = r
            if tid is not None:
                r = q('SELECT name FROM meta_tabular WHERE id=?', (tid,)).fetchone()
                if r:
                    tab_name = r[0]
            target_labels[(oid, aid, tid)] = (obj_path, attr_name, attr_tabular, tab_name)

        # --- форматирование ---------------------------------------------------
        out = []
        out.append(f'Анализ влияния: {header_label}')
        out.append(RIGHTS_NOTE)

        # границы анализа — сразу после заголовка
        out.append('Границы анализа: привилегированный режим не извлекается;'
                   ' динамические вызовы через Вычислить/Выполнить не учтены;'
                   ' состав ролей профиля пользователя на стороне ИБ;'
                   ' RLS-шаблоны не выполняются')

        json_entries = []
        for tkey in page_keys:
            target_uuid, target_object_id, target_attr_id, target_tabular_id, \
                sub_index, collection_uuid = tkey
            info = target_labels.get(
                (target_object_id, target_attr_id, target_tabular_id),
                (None, None, None, None))
            obj_path, attr_name, attr_tabular, tab_name = info
            label = _target_label(
                obj_path, attr_name, attr_tabular, tab_name, target_uuid,
                sub_index, collection_uuid)
            rights = targets[tkey]
            # первая запись прав для заголовка цели
            right_uuid, value, _rls = rights[0]
            out.append(f'{label} — право {right_uuid[:RIGHT_UUID_PREFIX]}={value}')

            # RLS
            if any(r[2] for r in rights):
                out.extend(_rls_lines(rights, full=full))

            # --- поиск методов, обращающихся к объекту (эвристика LIKE) -------
            methods = []
            if obj_path:
                # эвристика: LIKE по тексту модуля с путём объекта
                # путь вида 'Catalog/Имя' — ищем в body модуля
                obj_like = obj_path.replace("'", "''")
                for row in q(
                    'SELECT m.name, m.line_start, mo.path'
                    ' FROM method m'
                    ' JOIN module mod ON m.module_id = mod.id'
                    ' JOIN meta_object mo ON mod.object_id = mo.id'
                    ' WHERE mod.body LIKE ?'
                    ' ORDER BY mo.path, m.line_start'
                    ' LIMIT 20',
                    (f'%{obj_like}%',)).fetchall():
                    methods.append((ru_path(row[2]), row[0], row[1]))

            if methods:
                out.append('  Методы, которые могут сломаться:')
                for mod_path, meth_name, line_start in methods:
                    out.append(f'    - {mod_path}.{meth_name} (строка {line_start})')
            else:
                out.append('  Методы, которые могут сломаться: не обнаружены')

            # --- СКД-запросы, использующие объект (эвристика LIKE) -------------
            skd = []
            if obj_path:
                obj_like = obj_path.replace("'", "''")
                for row in q(
                    'SELECT sq.query, mo.path'
                    ' FROM skd_query sq'
                    ' JOIN meta_object mo ON sq.object_id = mo.id'
                    ' WHERE sq.query LIKE ?'
                    ' ORDER BY mo.path'
                    ' LIMIT 10',
                    (f'%{obj_like}%',)).fetchall():
                    skd.append(ru_path(row[1]))

            if skd:
                out.append('  СКД-запросы, которые используют:')
                for skd_path in skd:
                    out.append(f'    - {skd_path}')
            else:
                out.append('  СКД-запросы, которые используют: не обнаружены')

            # --- программные проверки прав (эвристика) -------------------------
            checks = []
            if obj_path:
                obj_like = obj_path.replace("'", "''")
                for row in q(
                    'SELECT m.name, m.line_start, mo.path'
                    ' FROM method m'
                    ' JOIN module mod ON m.module_id = mod.id'
                    ' JOIN meta_object mo ON mod.object_id = mo.id'
                    ' WHERE mod.body LIKE ? AND mod.body LIKE ?'
                    ' ORDER BY mo.path, m.line_start'
                    ' LIMIT 20',
                    (f'%{obj_like}%', '%ПравоДоступа%')).fetchall():
                    checks.append((ru_path(row[2]), row[0], row[1]))

            if checks:
                out.append('  Программные проверки прав (эвристика):')
                for mod_path, meth_name, line_start in checks:
                    out.append(f'    - {mod_path}.{meth_name} (строка {line_start})')
            else:
                out.append('  Программные проверки прав (эвристика): не обнаружены')

            # видимость интерфейса — вне анализа
            out.append('  Видимость интерфейса (формы/команды): вне анализа')

            # JSON-представление записи
            rls_texts = []
            for _right, _val, rls in rights:
                if not rls:
                    continue
                text = ' '.join(str(rls).split())
                if not full and len(text) > RLS_TEXT_LIMIT:
                    text = text[:RLS_TEXT_LIMIT] + '… (обрезано)'
                rls_texts.append(text)
            json_entries.append({
                'target': label,
                'target_uuid': target_uuid,
                'right_uuid': right_uuid,
                'value': value,
                'methods': [{'module': mp, 'method': mn, 'line': ln}
                            for mp, mn, ln in methods] or None,
                'skd_queries': skd or None,
                'programmatic_checks': [{'module': mp, 'method': mn, 'line': ln}
                                        for mp, mn, ln in checks] or None,
                'rls_texts': rls_texts or None,
            })

        # итоговая строка
        shown_start = offset + 1 if total else 0
        shown_end = offset + len(page_keys)
        tail = (f'— всего потерянных целей {total};'
                f' показано {shown_start}–{shown_end}')
        if shown_end < total:
            tail += f'; следующий вызов с offset={shown_end}'
        else:
            tail += '; это все результаты'
        tail += ('; вывод неполон: привилегированный режим не извлекается;'
                 ' динамические вызовы через Вычислить/Выполнить не учтены;'
                 ' состав ролей профиля пользователя на стороне ИБ;'
                 ' RLS-шаблоны не выполняются')
        out.append(tail)

        if format == 'json':
            json_limits = []
            json_limits.append(
                'вывод неполон: привилегированный режим не извлекается;'
                ' динамические вызовы через Вычислить/Выполнить не учтены;'
                ' состав ролей профиля пользователя на стороне ИБ;'
                ' RLS-шаблоны не выполняются')
            if shown_end < total:
                json_limits.append(
                    f'страница {shown_start}–{shown_end} из {total};'
                    f' следующий offset={shown_end}')
            completeness = {
                'total_targets': total,
                'shown_targets': len(page_keys),
            }
            if has_single:
                completeness['role'] = ru_path(rpath)
            else:
                completeness['roles_before'] = list(roles_before)
                completeness['roles_after'] = list(roles_after)
                completeness['roles_before_missing'] = len(missing_before)
                completeness['roles_after_missing'] = len(missing_after)
            meta = _db_meta(self, db)
            env = _json_envelope(
                'role_impact', meta,
                {'object': ru_path(path) if path else None,
                 'entries': json_entries},
                completeness=completeness,
                limits=json_limits)
            return json.dumps(env, ensure_ascii=False, indent=2)
        return '\n'.join(out)

    def module_outline(self, path, code_name='obj', exclude=None, db=None):
        path = self.resolve_path(path, db)
        row = self.conn(db).execute(
            'SELECT m.body FROM module m JOIN meta_object o ON o.id=m.object_id '
            'WHERE o.path=? AND m.code_name=?', (path, code_name)).fetchone()
        if not row or not row[0]:
            return f'модуль не найден: {path} ({code_name})'
        if exclude:
            return _outline_exclude(row[0], str(exclude))
        return row[0]

    def _method_row(self, path, code_name, name, db=None):
        """Строка метода: kind, name, signature, directives, description, body,
        is_export, контекст модуля, line_start — либо None."""
        path = self.resolve_path(path, db)
        return self.conn(db).execute(
            'SELECT mt.kind, mt.name, mt.signature, mt.directives, '
            'mt.description, mt.body, mt.is_export, m.context, mt.line_start '
            'FROM method mt JOIN module m ON m.id=mt.module_id '
            'JOIN meta_object o ON o.id=m.object_id '
            'WHERE o.path=? AND m.code_name=? AND LOWER(mt.name)=LOWER(?)',
            (path, code_name, name)).fetchone()

    def bsl_ctx(self, db=None):
        """Контекст анализа BSL базы (кэш: строится секунды на большой базе)."""
        alias = self._alias(db)
        self._refresh_if_changed(alias)
        info = self.dbs[alias]
        if info.get('bsl') is None:
            from .bsl_analyzer import BslContext
            info['bsl'] = BslContext(info['conn'])
        return info['bsl']

    def event_index(self, db=None):
        """Подписки на события базы (кэш): по пути, по источнику, по обработчику.

        Источник подписки хранится в заголовке «источниковым» uuid объекта
        (header_props.self_ref_uuid), а обработчик — обычным meta_object.uuid
        общего модуля, поэтому карта uuid -> путь строится обходом
        meta_object.header_json. На УНФ это 1.1 с на 23513 объектов: обход
        делается один раз на базу и только если подписки в ней вообще есть.
        """
        alias = self._alias(db)
        self._refresh_if_changed(alias)
        info = self.dbs[alias]
        if info.get('events') is None:
            info['events'] = _build_event_index(info['conn'])
        return info['events']

    def uuid_map(self, db=None):
        """{meta_object.uuid: (путь, тип)} одной базы (кэш).

        Состав плана обмена перечисляет объекты их обычными uuid — их ещё надо
        превратить в пути; на УНФ это 23513 строк одним запросом.
        """
        alias = self._alias(db)
        self._refresh_if_changed(alias)
        info = self.dbs[alias]
        if info.get('uuids') is None:
            info['uuids'] = {u: (p, t) for p, t, u in info['conn'].execute(
                'SELECT path, type, uuid FROM meta_object'
                ' WHERE uuid IS NOT NULL')}
        return info['uuids']

    def other_aliases(self, db=None):
        """Алиасы остальных открытых баз, кроме указанной/активной.

        Расширение и внешняя обработка обращаются к объектам основной
        конфигурации, которых в их собственной базе нет. Когда основная база
        открыта рядом, искать надо и в ней — иначе ответ «объект не найден»
        уводит модель в ручную проверку.
        """
        alias = self._alias(db)
        return [a for a in self.dbs if a != alias]

    def _expected_sha(self, expect, alias):
        """Ожидаемый отпечаток базы из expect={алиас: sha256}; None, если не задан."""
        for key, value in (expect or {}).items():
            if str(key).lower() == str(alias).lower():
                return str(value)
        return None

    def _sha_note(self, alias, want):
        """Причина несоответствия ожидаемому снимку; None — отпечаток совпал.

        Отпечаток — source.file_sha256 (хранится при извлечении, заново не
        вычисляется); сравнение префиксное, регистр не важен.
        """
        stored = _source_row(self.conn(alias)).get('file_sha256') or ''
        if not stored:
            return ('отпечаток исходника не сохранён (база собрана раньше '
                    'появления отпечатков) — ожидаемый снимок не подтвердить')
        if not stored.lower().startswith(str(want).lower()):
            return (f'снимок не соответствует ожидаемому: ожидали {want}, '
                    f'отпечаток базы {stored}')
        return None

    def resolve_scope(self, db=None, scope=None, expect=None):
        """Область разрешения зависимостей (feedback п.4).

        Комбинацию основной конфигурации и расширений задаёт scope (список
        алиасов); None — все открытые базы рядом, как раньше. expect
        ({алиас: file_sha256 или префикс}) закрепляет снимки: база с другим
        отпечатком исключается из области с явной причиной, а для запрошенной
        базы — ошибка запроса (иначе ответ был бы про другой релиз).

        Возвращает (in_scope, outside, rejected): чужие базы области, открытые
        ВНЕ области, исключённые [(алиас, причина)].
        """
        alias = self._alias(db)
        expect = expect or {}
        for key in expect:
            if not any(a.lower() == str(key).lower() for a in self.dbs):
                raise UserError(
                    f'ожидаемый снимок задан для неоткрытой базы «{key}» '
                    '(открыты: ' + ', '.join(self.dbs) + ')')
        want = self._expected_sha(expect, alias)
        if want is not None:
            note = self._sha_note(alias, want)
            if note:
                raise UserError(f'база «{alias}»: {note}')
        if scope is None:
            candidates = [a for a in self.dbs if a != alias]
        else:
            candidates = []
            for item in scope:
                actual = next((a for a in self.dbs
                               if a.lower() == str(item).lower()), None)
                if actual is None:
                    raise UserError(
                        f'в области разрешения нет базы «{item}» — открыты: '
                        + ', '.join(self.dbs))
                if actual != alias and actual not in candidates:
                    candidates.append(actual)
        in_scope, rejected = [], []
        for a in candidates:
            want = self._expected_sha(expect, a)
            note = self._sha_note(a, want) if want is not None else None
            if note:
                rejected.append((a, note))
            else:
                in_scope.append(a)
        outside = [a for a in self.dbs
                   if a != alias and a not in in_scope
                   and a not in [r[0] for r in rejected]]
        return in_scope, outside, rejected

    def foreign_manager(self, db, manager, name, aliases=None):
        """[(алиас, путь)] — объекты метаданных, найденные в базах области.

        aliases=None — все остальные открытые базы (прежнее поведение);
        список — только базы области разрешения; находок может быть
        несколько, неоднозначность показывает вызывающий код.
        """
        hits = []
        for alias in (self.other_aliases(db) if aliases is None else aliases):
            target = self.bsl_ctx(alias).resolve_manager(manager, name)
            if target is not None:
                hits.append((alias, target))
        return hits

    def foreign_module(self, db, module, method, aliases=None):
        """[(алиас, пометка)] — общие модули, найденные в базах области."""
        hits = []
        for alias in (self.other_aliases(db) if aliases is None else aliases):
            ctx = self.bsl_ctx(alias)
            found = ctx.common_module(module)
            if found is None:
                continue
            row = ctx.common_method(found['name'], method)
            if row is None:
                hits.append((alias,
                             f'общий модуль есть в базе «{alias}», но метода '
                             f'{method} в нём нет'))
                continue
            state = ('Экспорт' if row[0]
                     else 'не Экспорт — вызов извне не работает')
            hits.append((alias,
                         f'общий модуль в базе «{alias}»: {method} — {state}'))
        return hits

    def _methods_containing(self, needle, db, limit=400):
        """Строки (path, code_name, name, body, line_start) методов с needle в теле.

        Обратный индекс для графа вызовов: FTS по телам, если он есть (игла
        оборачивается в кавычки — спецсимволы запрос не ломают), иначе
        body_has (полный скан). Кандидаты потом точно фильтрует
        bsl_analyzer.call_sites — упоминания в комментариях рёбрами не станут.
        """
        conn = self.conn(db)
        info = self.dbs[self._alias(db)]
        fts = self._fts_filter(info, conn, needle) if len(needle) >= 3 else None
        if fts:
            cond, params = fts[0][len(' AND '):], list(fts[1])
        else:
            cond, params = 'body_has(mt.body, ?)', [needle.lower()]
        return conn.execute(
            'SELECT o.path, m.code_name, mt.name, mt.body, mt.line_start'
            ' FROM method mt'
            ' JOIN module m ON m.id=mt.module_id'
            ' JOIN meta_object o ON o.id=m.object_id'
            f' WHERE {cond} ORDER BY mt.id LIMIT ?', params + [limit]).fetchall()

    def _module_method_row(self, path, name, db):
        """Строка метода (9 колонок _method_row) из любого модуля объекта."""
        return self.conn(db).execute(
            'SELECT mt.kind, mt.name, mt.signature, mt.directives, '
            'mt.description, mt.body, mt.is_export, m.context, mt.line_start '
            'FROM method mt JOIN module m ON m.id=mt.module_id '
            'JOIN meta_object o ON o.id=m.object_id '
            'WHERE o.path=? AND LOWER(mt.name)=LOWER(?) LIMIT 1',
            (path, name)).fetchone()

    def _module_method_names(self, path, db):
        """{имя в нижнем регистре: исходное имя} методов всех модулей объекта."""
        return {n.lower(): n for n, in self.conn(db).execute(
            'SELECT mt.name FROM method mt '
            'JOIN module m ON m.id=mt.module_id '
            'JOIN meta_object o ON o.id=m.object_id WHERE o.path=?', (path,))}

    def _rows_mark(self, row, diff_row, diff_alias):
        """Связь узла графа с различиями: вердикт method_compare против другой базы."""
        if not diff_alias:
            return ''
        if row is None or diff_row is None:
            return f'  [к базе «{diff_alias}»: метод не найден в одной из баз]'
        verdict = compare.release_verdict(
            compare.method_compare(row, diff_row))
        return f'  [к базе «{diff_alias}»: {verdict}]'

    def _diff_mark(self, path, code_name, name, db, diff_alias):
        if not diff_alias:
            return ''
        return self._rows_mark(
            self._method_row(path, code_name, name, db),
            self._method_row(path, code_name, name, diff_alias), diff_alias)

    def _callers_of(self, path, code_name, name, db, diff_alias=None):
        """Входящие рёбра графа: вызовы из кода, платформенные связи, строковая диспетчеризация.

        Вызовы проверяются лексически (bsl_analyzer.call_sites). Подписки на
        события и перехваты расширения — регистрация, а не факт исполнения,
        поэтому помечены «платформа». Строковая диспетчеризация
        (Вычислить/Выполнить) остаётся «не подтверждено»: неизвестная цель
        известной не становится (feedback п.5).
        """
        from .bsl_analyzer import call_sites
        edges = []
        ctx = self.bsl_ctx(db)
        for cpath, ccode, cname, cbody, cstart in \
                self._methods_containing(name, db):
            for line, form, left, conds in call_sites(cbody or '', name):
                edge = {'kind': 'code', 'path': cpath, 'code': ccode,
                        'name': cname, 'line': (cstart or 1) + line - 1,
                        'conditions': conds}
                if form == 'string':
                    edge['kind'] = 'string'
                    edge['resolution'] = (f'{left}("{name}") — диспетчеризация '
                                          'строкой, цель не подтверждена')
                elif form == 'dotted':
                    module = ctx.common_module(left)
                    if module is not None:
                        if module['path'] != path:
                            continue  # одноимённый метод другого модуля
                        edge['resolution'] = f'прямой вызов общего модуля {left}'
                    else:
                        edge['resolution'] = (f'вызов через «{left}.» — '
                                              'объект/переменная, цель '
                                              'статически не подтверждена')
                else:
                    edge['resolution'] = ('голый вызов: метод того же модуля '
                                          'или глобальный контекст')
                edge['mark'] = self._diff_mark(cpath, ccode, cname, db,
                                               diff_alias)
                edges.append(edge)
        # платформа: подписки на события (вызова в коде нет)
        for entry in self.event_index(db)['by_handler'].get(
                (path, name.lower()), []):
            edges.append({
                'kind': 'platform',
                'text': f'подписка на событие {ru_path(entry["path"])}'
                        + (f' (событие {entry["event"]})'
                           if entry.get('event') else '')
                        + ': обработчик вызывает платформа; регистрация — '
                          'не факт исполнения',
                'resolution': 'платформа: подписка на событие'})
        # платформа: перехваты расширения директивами в этой же базе
        for cpath, ccode, cname, dirs in self.conn(db).execute(
                'SELECT o.path, m.code_name, mt.name, mt.directives '
                'FROM method mt JOIN module m ON m.id=mt.module_id '
                'JOIN meta_object o ON o.id=m.object_id '
                'WHERE LOWER(mt.directives) LIKE ?',
                (f'%("{name.lower()}")%',)):
            for directive, target in compare.parse_intercepts(dirs):
                if target.lower() == name.lower():
                    edges.append({
                        'kind': 'platform',
                        'text': f'перехват &{directive}("{target}"): '
                                f'{ru_path(cpath)} ({ccode})::{cname} — '
                                'применяет платформа, не вызов из кода',
                        'resolution': f'платформа: перехват &{directive}'})
        return edges

    def _format_edge(self, edge, depth):
        if edge['kind'] == 'platform':
            return (f'  глубина {depth}: {edge["text"]} '
                    f'(разрешение: {edge["resolution"]})')
        line = (f'  глубина {depth}: {ru_path(edge["path"])} ({edge["code"]})::'
                f'{edge["name"]} — строка {edge["line"]}')
        if edge.get('conditions'):
            line += f'; условия: {", ".join(edge["conditions"])}'
        line += f' (разрешение: {edge["resolution"]})'
        return line + edge.get('mark', '')

    def _call_graph(self, path, code_name, name, row, report, db,
                    callers, depth, diff_db):
        """Секции графа вызовов: входящие (callers) и нисходящие при depth > 1.

        У каждого перехода — строка исходника, условия (статическое приближение)
        и способ разрешения; с diff_db узлы связаны с различиями (вердикт
        method_compare). Обход ограничен: глубина ≤ 3, не больше 60 переходов
        на раздел.
        """
        from .bsl_analyzer import (analyze, call_sites, caller_context,
                                   conditions_at, split_params)
        diff_alias = self._alias(diff_db) if diff_db else None
        cap = 60
        out = []
        if callers:
            out.append(f'\nВызывающие методы (обход вглубь до {depth}; у каждого '
                       'перехода строка, условия и способ разрешения):')
            level = [(path, code_name, name)]
            seen = {(path.lower(), name.lower())}
            shown = 0
            for d in range(1, depth + 1):
                nxt, hidden = [], 0
                for p, code, mname in level:
                    for edge in self._callers_of(p, code, mname, db,
                                                 diff_alias):
                        if shown < cap:
                            out.append(self._format_edge(edge, d))
                            shown += 1
                        else:
                            hidden += 1
                        if edge['kind'] == 'code':
                            key = (edge['path'].lower(), edge['name'].lower())
                            if key not in seen:
                                seen.add(key)
                                nxt.append((edge['path'], edge['code'],
                                            edge['name']))
                if hidden:
                    out.append(f'  … и ещё {hidden} переходов на этой глубине '
                               f'(потолок {cap})')
                level = nxt
                if not level:
                    break
            if not shown:
                out.append('  вызывающих не найдено: метод не вызывается из '
                           'кода, и на него не указывают подписки и перехваты')
        if depth > 1:
            out.append(f'\nГраф вызовов вниз (глубина до {depth}; прямые вызовы '
                       'перечислены в разделах выше):')
            ctx = self.bsl_ctx(db)
            seen = {(path.lower(), name.lower())}
            level = [(path, name, row, report)]
            shown = 0
            for d in range(2, depth + 1):
                nxt, hidden = [], 0
                for p, mname, mrow, mreport in level:
                    body = mrow[5] or ''
                    edges = []
                    for mod, meth, line, _state in mreport['modules']:
                        module = ctx.common_module(mod)
                        if module is None:
                            continue
                        nrow = self._module_method_row(module['path'], meth, db)
                        if nrow is not None:
                            edges.append((module['path'], meth, nrow, line,
                                          f'прямой вызов общего модуля {mod}'))
                    own_names = self._module_method_names(p, db)
                    for pname in mreport['plain_calls']:
                        target = own_names.get(pname.lower())
                        if target is None or target.lower() == mname.lower():
                            continue
                        nrow = self._module_method_row(p, target, db)
                        if nrow is None:
                            continue
                        for line, form, _left, _c in call_sites(body, pname):
                            if form == 'plain':
                                edges.append((p, target, nrow, line,
                                              'голый вызов: метод того же модуля'))
                                break
                    for npath, nmeth, nrow, line, resolution in edges:
                        key = (npath.lower(), nmeth.lower())
                        fresh = key not in seen
                        nrep = None
                        if fresh:
                            seen.add(key)
                            nrep = analyze(nrow[5] or '', ctx,
                                           params=split_params(nrow[2] or ''),
                                           caller_context=caller_context(
                                               nrow[3], nrow[7]),
                                           self_name=nrow[1])
                        if shown < cap:
                            conds = conditions_at(body, line)
                            mark = ''
                            if diff_alias:
                                drow = self._module_method_row(npath, nmeth,
                                                               diff_alias)
                                mark = self._rows_mark(nrow, drow, diff_alias)
                            summary = (f'; в цели: метаданных '
                                       f'{len(nrep["metadata"])}, запросов '
                                       f'{len(nrep["queries"])}'
                                       if nrep is not None else '')
                            out.append(
                                f'  глубина {d}: {ru_path(p)}.{mname} -> '
                                f'{ru_path(npath)}.{nmeth} — строка '
                                f'{(mrow[8] or 1) + line - 1}'
                                + (f'; условия: {", ".join(conds)}'
                                   if conds else '')
                                + f' (разрешение: {resolution}{summary})'
                                + mark)
                            shown += 1
                        else:
                            hidden += 1
                        if nrep is not None:
                            nxt.append((npath, nmeth, nrow, nrep))
                if hidden:
                    out.append(f'  … и ещё {hidden} переходов на этой глубине '
                               f'(потолок {cap})')
                level = nxt
                if not level:
                    break
        return out

    def get_method(self, path, code_name, name, db=None, body_only=False):
        row = self._method_row(path, code_name, name, db)
        if not row:
            path = self.resolve_path(path, db)
            missing = self._object_missing_note(path, db)
            message = missing or f'метод не найден: {path} ({code_name}) :: {name}'
            if body_only:
                raise UserError(message)
            return message
        if body_only:
            return row[5]
        head = f'{row[0]} {row[1]}({row[2]})' + (' Экспорт' if row[6] else '')
        parts = [head]
        if row[3]:
            parts.append('директивы: ' + row[3])
        if row[4]:
            parts.append('описание:\n' + row[4])
        subs = self.event_index(db)['by_handler'].get(
            (self.resolve_path(path, db), str(name).lower()))
        if subs:
            # обработчик подписки вызывает платформа: в коде конфигурации
            # вызова нет, и лексический анализ его не показывает
            parts.append(_method_subscriptions_line(subs))
        parts.append('тело:\n' + row[5])
        return '\n'.join(parts)

    def find_method_context(self, path, code_name, name, match='', before=20,
                            after=20, limit=3, offset=0, db=None):
        """Фрагмент тела метода вокруг вхождения match + маркеры точки вставки."""
        row = self._method_row(path, code_name, name, db)
        if not row:
            rpath = self.resolve_path(path, db)
            missing = self._object_missing_note(rpath, db)
            if missing:
                return missing
            return (f'метод не найден: {rpath} '
                    f'({code_name}) :: {name}')
        lines = (row[5] or '').splitlines()
        start = row[8] or 1
        before, after = max(0, int(before)), max(0, int(after))
        out = [f'{row[0]} {row[1]}({row[2]}) — строки модуля '
               f'{start}..{start + len(lines) - 1}'
               + (f'; директивы {row[3]}' if row[3] else '')]
        needle = (match or '').strip()
        if needle:
            hits = [i for i, line in enumerate(lines)
                    if needle.lower() in line.lower()]
            if not hits:
                out.append(f'в теле метода не найдено: {needle}')
                out.append('Полное тело — get_method; поиск по другим методам '
                           '— find_methods')
                return '\n'.join(out)
        else:
            out.append('match не задан — показано начало тела; передайте match '
                       '(строку или вызов), чтобы получить точку вставки')
            hits = [0]
        # вхождения листаются limit/offset: каждое можно дочитать,
        # а не «уточнять match», пока совпадения не кончатся
        limit = max(1, min(int(limit), MAX_PAGE_LIMIT))
        offset = page_offset(offset)
        total = len(hits)
        end = min(offset + limit, total)
        for i in hits[offset:end]:
            low, high = max(0, i - before), min(len(lines), i + after + 1)
            out.append(f'--- вхождение: строка {start + i} '
                       f'(показано {start + low}..{start + high - 1}) ---')
            for j in range(low, high):
                out.append(f'{">>" if j == i else "  "} {start + j}: {lines[j]}')
            prev_op = next((lines[k].strip() for k in range(i - 1, -1, -1)
                            if lines[k].strip()), '')
            next_op = next((lines[k].strip() for k in range(i + 1, len(lines))
                            if lines[k].strip()), '')
            out.append(f'Маркеры вставки у строки {start + i}:')
            out.append(f'  предыдущий оператор: {prev_op or "(начало метода)"}')
            out.append(f'  следующий оператор:  {next_op or "(конец метода)"}')
        if offset or end < total:
            out.append(page_note(total, offset, end - offset,
                                 detail=' вхождений'))
        return '\n'.join(out)

    def method_dependencies(self, path, code_name, name, db=None,
                            scope=None, expect=None,
                            callers=False, depth=1, diff_db=None):
        """Что использует метод: общие модули, метаданные, запросы, параметры.

        scope — область разрешения недостающих зависимостей (список алиасов:
        комбинация основной конфигурации и расширений); expect — ожидаемые
        отпечатки исходников {алиас: sha256 или префикс} (feedback п.4):
        зависимость из старого релиза не «восстанавливается», если база вне
        области или её снимок не совпал.

        callers — входящие рёбра графа вызовов (кто вызывает метод), depth
        (1..3) — глубина обхода, diff_db — база, против которой узлы графа
        помечаются изменениями (feedback п.5).
        """
        from .bsl_analyzer import analyze, caller_context, split_params
        row = self._method_row(path, code_name, name, db)
        if not row:
            rpath = self.resolve_path(path, db)
            missing = self._object_missing_note(rpath, db)
            if missing:
                return missing
            return (f'метод не найден: {rpath} '
                    f'({code_name}) :: {name}')
        in_scope, outside, rejected = self.resolve_scope(db, scope, expect)
        kind, mname, sig, dirs, _desc, body, exp, mod_ctx, start = row
        params = split_params(sig)
        ctx = self.bsl_ctx(db)
        report = analyze(body or '', ctx, params=params,
                         caller_context=caller_context(dirs, mod_ctx),
                         self_name=mname)
        out = [f'{kind} {mname}({sig})' + (' Экспорт' if exp else '')]
        out.append(f'Контекст: {dirs or "директив нет"}'
                   + (f'; контекст модуля: {mod_ctx}' if mod_ctx else ''))
        out.append(f'Параметры: {", ".join(params) if params else "нет"}')
        if scope is None:
            area = ('эта база + все открытые рядом (передайте scope=[алиасы], '
                    'чтобы задать область явно)'
                    if self.other_aliases(db) else 'только эта база')
        else:
            area = 'эта база' + (''.join(f' + «{a}»' for a in in_scope)
                                 if in_scope else ' (других баз в области нет)')
        out.append(f'Область разрешения зависимостей: {area}')
        for r_alias, reason in rejected:
            out.append(f'  база «{r_alias}» ИСКЛЮЧЕНА из области: {reason}')

        out.append('\nОбщие модули и их методы:')
        if not report['modules']:
            out.append('  вызовов общих модулей не найдено')
        for module, method, line, state in report['modules']:
            out.append(f'  строка {start + line - 1}: {module}.{method} — {state}')

        out.append('\nМетаданные в коде:')
        if not report['metadata']:
            out.append('  ссылок на объекты метаданных не найдено')
        for manager, obj, line, target in report['metadata']:
            if target:
                shown = ru_path(target)
            else:
                hits = self.foreign_manager(db, manager, obj,
                                            aliases=in_scope)
                if len(hits) > 1:
                    shown = ('НЕОДНОЗНАЧНО: найдено в нескольких базах области '
                             '(' + ', '.join(f'«{a}»' for a, _ in hits)
                             + ') — сузьте scope')
                elif hits:
                    f_alias, other = hits[0]
                    shown = ('в этой базе НЕТ — есть в базе '
                             f'«{f_alias}»: ' + ru_path(other))
                else:
                    out_hits = (self.foreign_manager(db, manager, obj,
                                                     aliases=outside)
                                if outside else [])
                    if out_hits:
                        shown = ('НЕ НАЙДЕНО в области разрешения; есть только '
                                 f'ВНЕ области в базе «{out_hits[0][0]}» — '
                                 'для этой комбинации не используется')
                    else:
                        shown = 'НЕ НАЙДЕНО в этой базе' + (
                            ' и в открытых рядом'
                            if scope is None and self.other_aliases(db)
                            else (' и в базах области'
                                  if scope is not None else ''))
            out.append(f'  строка {start + line - 1}: {manager}.{obj} -> {shown}')

        if report['manager_calls']:
            out.append('\nМетоды менеджеров коллекций:')
            for manager, method, line in report['manager_calls']:
                if self.syntax:
                    key = (manager.lower() + 'менеджер', method.lower())
                    tid = self.syntax['manager_methods'].get(key)
                    status = (f'метод платформы, syntax_card(id={tid})'
                              if tid is not None else
                              'метод не найден в справке этого менеджера')
                else:
                    status = 'не проверено: синтакс-помощник не подключён'
                out.append(f'  строка {start + line - 1}: {manager}.{method}() — {status}')

        out.append('\nЗапросы в коде:')
        if not report['queries']:
            out.append('  текстов запросов не найдено')
        had_errors = False
        for line, query, complete, errors, unverified in report['queries']:
            head = f'  строка {start + line - 1}'
            if not complete:
                out.append(f'{head}: запрос собирается по частям — '
                           'проверка парсером пропущена')
                continue
            had_errors = had_errors or bool(errors)
            out.append(f'{head}: ошибок {len(errors)}, '
                       f'непроверенных полей {len(unverified)}')
            for err in errors[:6]:
                out.append(f'    ! {ru_text(err)}')
            for ref in unverified[:6]:
                out.append(f'    ? {ref} (схема параметра-таблицы неизвестна)')
        others = self.other_aliases(db)
        if had_errors and others:
            # запрос расширения может обращаться к таблицам основной конфигурации;
            # контексты двух баз не сливаются, поэтому подсказываем явную проверку
            names = ', '.join(others)
            out.append('  ошибки запросов получены по метаданным ЭТОЙ базы; если '
                       f'запрос про таблицы другой открытой базы ({names}), '
                       'проверьте тот же текст в её контексте: check_query(text, '
                       'db=<алиас>)')
        if report['tables']:
            out.append('  таблицы запросов: ' + ', '.join(report['tables'][:20]))
        if report['fields']:
            out.append('  поля запросов: ' + ', '.join(report['fields'][:30]))

        if report['context_warnings']:
            out.append('\nКонтекст клиент/сервер:')
            out.extend(f'  ! {w}' for w in report['context_warnings'])
        if report['unknown']:
            foreign, unresolved = [], []
            for left, right, line in report['unknown'][:20]:
                hits = self.foreign_module(db, left, right, aliases=in_scope)
                item = f'  строка {start + line - 1}: {left}.{right}'
                if len(hits) > 1:
                    foreign.append(
                        f'{item} — НЕОДНОЗНАЧНО: общий модуль есть в базах '
                        + ', '.join(f'«{a}»' for a, _ in hits)
                        + ' (сузьте scope)')
                elif hits:
                    foreign.append(f'{item} — {hits[0][1]}')
                else:
                    out_hits = (self.foreign_module(db, left, right,
                                                    aliases=outside)
                                if outside else [])
                    if out_hits:
                        foreign.append(
                            f'{item} — в области разрешения НЕТ; есть только '
                            'вне области: ' + out_hits[0][1])
                    else:
                        unresolved.append(item)
            if foreign:
                out.append('\nЗависимости из другой открытой базы (в этой их нет '
                           '— так расширение или внешняя обработка обращается '
                           'к основной конфигурации):'
                           if scope is None else
                           '\nЗависимости, не найденные в этой базе (область '
                           'разрешения и находки вне её):')
                out.extend(foreign)
            if unresolved:
                out.append('\nНе разрешено (не общий модуль, не менеджер '
                           'метаданных и не локальная переменная — вероятно, '
                           'реквизит формы/объекта или глобальный контекст):')
                out.extend(unresolved)
        if report['plain_calls']:
            out.append('\nВызовы без точки (методы этого модуля или глобальные '
                       'методы платформы — не проверялись): '
                       + ', '.join(report['plain_calls'][:25]))
        if report['dynamic_calls']:
            out.append('\nДинамические вызовы (строковые литералы как имена):')
            for line, func, literal, resolution in report['dynamic_calls']:
                out.append(f'  строка {start + line - 1}: '
                           f'{func}("{literal}") — {resolution}')
        depth = max(1, min(int(depth or 1), 3))
        if callers or depth > 1:
            out.extend(self._call_graph(path, code_name, name, row, report,
                                        db, bool(callers), depth, diff_db))
        return '\n'.join(out)

    def method_result_schema(self, path, code_name, name, db=None):
        """Из чего состоит таблица/структура, которую возвращает метод."""
        from .bsl_analyzer import result_schema
        row = self._method_row(path, code_name, name, db)
        if not row:
            return (f'метод не найден: {self.resolve_path(path, db)} '
                    f'({code_name}) :: {name}')
        kind, mname, sig, _dirs, _desc, body, _exp, _ctx, start = row
        found, notes = result_schema(body or '')
        out = [f'{kind} {mname}({sig})']
        if not found and not notes:
            out.append('Признаков создания таблицы значений, структуры или '
                       'запроса в теле не найдено — состав результата по коду '
                       'не определяется (возможно, он возвращается из другого '
                       'метода или это объект метаданных).')
            return '\n'.join(out)
        by_kind = {}
        for line_kind, column, line in found:
            by_kind.setdefault(line_kind, []).append((column, line))
        for line_kind, items in by_kind.items():
            out.append(f'{line_kind.capitalize()} '
                       f'({len(items)}): ' + '; '.join(
                           f'{c} [стр. {start + ln - 1}]' for c, ln in items[:40]))
        for note in notes:
            out.append(note)
        out.append('Внимание: это эвристика по тексту — имена из переменных и '
                   'колонки, добавленные в цикле или другом методе, сюда не '
                   'попадают. Точный состав даёт только выполнение кода.')
        return '\n'.join(out)

    def _fts_shard_conns(self, info):
        """Соединения приставных шардов индекса (read-only) — лениво и с кэшем.

        Кэш живёт в info и переживает вызов, а вызывают сервер из разных
        потоков (HTTP-обработчик на каждый запрос, TUI из своего), поэтому
        соединения открываются с check_same_thread=False, как основное, и
        ленивая инициализация идёт под блокировкой сервера: два параллельных
        поиска не должны открыть шарды дважды и потерять одни из соединений.
        """
        with self._lock:
            conns = info.get('fts_conn')
            if conns is None:
                conns = []
                for path in info.get('fts_shards') or ():
                    shard = sqlite3.connect(
                        'file:' + path.replace(os.sep, '/') + '?mode=ro',
                        uri=True, check_same_thread=False)
                    shard.execute('PRAGMA cache_size=-8192')
                    conns.append(shard)
                info['fts_conn'] = conns
            return conns

    def _fts_filter(self, info, conn, text, fts_syntax=False):
        """Условие «тело содержит text» по FTS-индексу: (фрагмент SQL, параметры).

        None — индекса нет, и вызывающий уходит на body_has. По умолчанию игла
        БУКВАЛЬНАЯ: оборачивается в кавычки (phrase query), а внутренние кавычки
        удваиваются — иначе фрагмент вида '"Отбор.Услуга"' ломал запрос fts5
        syntax error (отзыв LLM 2026-11-30). Спецсимволы FTS5 внутри фразы не
        интерпретируются; trigram ищет от трёх символов, поэтому более короткие
        иглы сюда не доходят. fts_syntax=True передаёт иглу как сырой FTS5-запрос
        (операторы AND/OR/NEAR, префиксы и т.п.) — для продвинутого поиска.

        Шарды лежат в ОТДЕЛЬНЫХ файлах, и ATTACH не подходит: лимит
        SQLITE_MAX_ATTACHED (10 по умолчанию) считается на соединение, а в
        мульти-базовом режиме их набирается больше. Поэтому выдачи шардов
        объединяются во временной таблице основного соединения — TEMP-схема
        доступна и при mode=ro, а rowid во всех шардах это method.id.

        Таблица temp._fts_hits ОДНА на соединение и пересоздаётся на каждом
        поиске: два одновременных поиска перезаписали бы совпадения друг
        друга. От этого защищает сериализация вызовов (_synchronized на
        handle) — инвариант «один вызов инструмента за раз» на сервер,
        поэтому имя таблицы не уникализируется на вызов или поток.
        """
        needle = text if fts_syntax else '"' + text.replace('"', '""') + '"'
        table = info.get('fts')
        if table:
            return (f' AND mt.id IN (SELECT rowid FROM {table} WHERE {table} MATCH ?)',
                    [needle])
        shards = self._fts_shard_conns(info)
        if not shards:
            return None
        hits = set()
        for shard in shards:
            hits.update(r[0] for r in shard.execute(
                f'SELECT rowid FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ?', (needle,)))
        conn.execute('DROP TABLE IF EXISTS temp._fts_hits')
        conn.execute('CREATE TEMP TABLE _fts_hits (id INTEGER PRIMARY KEY)')
        conn.executemany('INSERT INTO temp._fts_hits(id) VALUES (?)',
                         ((hit,) for hit in sorted(hits)))
        return ' AND mt.id IN (SELECT id FROM temp._fts_hits)', []

    def find_methods(self, mask='', text='', path=None, limit=20, offset=0,
                     scope='all', db=None, fts_syntax=False):
        """Поиск методов: mask — имя/сигнатура/описание, text — подстрока в теле.

        text по умолчанию БУКВАЛЬНЫЙ фрагмент (спецсимволы FTS не интерпретируются,
        кавычки внутри иглы допустимы — отзыв LLM 2026-11-30). fts_syntax=True
        включает синтаксис FTS5 (AND/OR/NEAR, префиксы) для продвинутого поиска.

        text отвечает на вопрос «где в коде это упоминается» — все обращения к
        объекту, все точки записи регистра, все вызовы общего модуля. По каждому
        совпадению выдаётся номер строки модуля и сама строка, поэтому искать
        дальше инструментом sql не нужно. Совпадений обычно больше страницы —
        выдача листается параметром offset; порядок строгий (по id метода,
        а он растёт вдоль объектов и модулей), поэтому страницы не пересекаются.

        scope ограничивает область совпадений в теле (отзыв LLM 2026-11-13:
        поиск засорялся ссылками на задачи в комментариях): 'all' — везде,
        'code' — только исполняемый код, 'strings' — только строковые литералы,
        'no_comments' — код и строки, без комментариев.

        path ограничивает поиск одним объектом — по ВСЕМ его модулям: сам
        объект, его формы, команды и прочие подобъекты (пользователь 2026-12-15).
        """
        scope = (scope or 'all').lower()
        if scope not in ('all', 'code', 'strings', 'no_comments'):
            raise UserError('scope должен быть all, code, strings или '
                            'no_comments')
        path = self.resolve_path(path, db) if path else None
        limit, offset = page_limit(limit), page_offset(offset)
        like = f'%{mask}%'
        like_ns = f'%{mask.replace(" ", "").lower()}%'
        # OR-группа обязана быть в скобках: AND связывается сильнее OR, и без
        # скобок фильтр по объекту применялся только к последней ветке — поиск
        # «в одном объекте» молча возвращал методы всей конфигурации
        cond = ('(mt.name LIKE ? OR mt.signature LIKE ? '
                'OR mt.description LIKE ? '
                "OR lower_ru(REPLACE(mt.name, ' ', '')) LIKE ?)")
        params = [like, like, like, like_ns]
        conn = self.conn(db)
        db_info = self.dbs[self._alias(db)]
        # trigram ищет от трёх символов, поэтому короткие иглы идут мимо индекса
        fts_filter = self._fts_filter(db_info, conn, text, fts_syntax=fts_syntax) \
            if text and len(text) >= 3 else None
        if text:
            if fts_filter:
                cond += fts_filter[0]
                params.extend(fts_filter[1])
                if scope != 'all':
                    # FTS даёт кандидатов, точную область решает функция
                    cond += ' AND body_has_scope(mt.body, ?, ?)'
                    params.extend([text, scope])
            else:
                # body_has — своя SQL-функция, регистронезависимая в обе стороны:
                # LIKE сворачивает регистр только для ASCII, а пара LIKE через OR
                # ловила бы лишь тот регистр, в котором игла передана
                if scope != 'all':
                    cond += ' AND body_has_scope(mt.body, ?, ?)'
                    params.extend([text, scope])
                else:
                    cond += ' AND body_has(mt.body, ?)'
                    params.append(text.lower())
        if path:
            # поиск в рамках объекта охватывает ВСЕ его модули: сам объект
            # (obj/mgr/…) и подобъекты — формы, команды, макеты… (их пути
            # начинаются с пути объекта). Спецсимволы LIKE в имени объекта
            # экранируются, чтобы '_' не стал одиночным wildcard.
            esc = path.replace('\\', '\\\\').replace('%', '\\%') \
                      .replace('_', '\\_')
            cond += " AND (o.path=? OR o.path LIKE ? ESCAPE '\\')"
            params.extend([path, esc + '/%'])
        tables = (' FROM method mt '
                  'JOIN module m ON m.id=mt.module_id '
                  'JOIN meta_object o ON o.id=m.object_id WHERE ')
        # extra=(text, scope): при поиске по FTS-индексу игла попадает не в
        # params, а во временную таблицу совпадений, и без неё ключ кэша совпал
        # бы у двух разных поисков; scope меняет условие — тоже часть ключа
        total = self.count_of(f'SELECT COUNT(*){tables}{cond}', params, db,
                              extra=(text, scope, fts_syntax))
        if not total:
            return f'в телах методов ничего не найдено: {text}' if text \
                else 'ничего не найдено'
        rows = conn.execute(
            'SELECT o.path, m.code_name, mt.kind, mt.name, mt.signature, '
            'mt.directives, mt.description'
            + (', mt.body, mt.line_start' if text else '')
            + tables + cond
            # порядок по первичному ключу: writer вставляет методы вдоль
            # объектов и модулей, поэтому выдача читается так же, как
            # «путь, модуль, строка», но планировщик снимает её прямо с
            # обхода таблицы (без temp B-tree) и обрывает на LIMIT —
            # сортировка всех совпадений на короткой игле стоила 3,3 с
            + ' ORDER BY mt.id LIMIT ? OFFSET ?',
            params + [limit, offset]).fetchall()
        out = []
        for row in rows:
            p, code, kind, name, sig, dirs, desc = row[:7]
            line = f'{ru_path(p)} ({code}) — {kind} {name}({sig})'
            if dirs:
                line += f' [{dirs}]'
            if text:
                hits = body_hits(row[7] or '', text, row[8] or 1, scope=scope)
                if hits:
                    line += '\n    ' + '\n    '.join(hits)
            elif desc:
                line += ' | ' + desc.splitlines()[0][:80]
            out.append(line)
        out.append('… ' + page_note(total, offset, len(rows)))
        if text:
            out.append('тело метода целиком — get_method, окно строк вокруг '
                       'нужного вызова — find_method_context')
        return '\n'.join(out)

    def form_bsl(self, path, limit=100, offset=0, db=None, full=False):
        """Процедура конструктора по сохранённому макету. Страницы по строкам."""
        from .form_export import FormError, read_form_bsl
        path = self.resolve_path(path, db)
        try:
            code, source = read_form_bsl(self.conn(db), path, full=full)
        except FormError as exc:
            raise UserError(str(exc)) from exc
        lines = code.rstrip('\n').split('\n')
        # В файле CLI предупреждение идёт отдельным комментарием.
        # В MCP источник виден в заголовке каждой страницы.
        if source == 'elem.json' and lines[0].startswith('//'):
            lines.pop(0)
        offset, limit = page_offset(offset), page_limit(limit)
        part = lines[offset:offset + limit]
        mode = 'частичное описание из elem.json' if source == 'elem.json' else source
        return '\n'.join([f'// Макет {ru_path(path)} ({mode})', *part,
                          '// ' + page_note(len(lines), offset, len(part), ' строк BSL')])

    def find_mxl(self, path=None, parameter=None, area=None, text=None,
                 limit=10, offset=0, db=None):
        """Страница макетов. Одновременные фильтры требуют связи параметра с областью."""
        limit, offset = page_limit(limit), page_offset(offset)
        conditions, args = [], []
        if path:
            path = self.resolve_path(path, db)
            conditions.append('(o.path=? OR o.parent_id IN (SELECT id FROM meta_object WHERE path=?))')
            args.extend((path, path))
        if parameter and area:
            conditions.append(
                'EXISTS (SELECT 1 FROM mxl_parameters p JOIN mxl_area_parameters ap '
                'ON ap.parameter_id=p.id JOIN mxl_areas a ON a.id=ap.area_id '
                'WHERE p.document_id=d.id AND p.name=? AND a.name=?)')
            args.extend((parameter, area))
        elif parameter:
            conditions.append('d.id IN (SELECT document_id FROM mxl_parameters WHERE name=?)')
            args.append(parameter)
        elif area:
            conditions.append('d.id IN (SELECT document_id FROM mxl_areas WHERE name=?)')
            args.append(area)
        if text:
            conditions.append('d.id IN (SELECT t.document_id FROM mxl_text_fts '
                              'JOIN mxl_text t ON t.id=mxl_text_fts.rowid WHERE mxl_text_fts MATCH ?)')
            args.append('"' + text.replace('"', '""') + '"')
        sql = ' FROM mxl_documents d JOIN meta_object o ON o.id=d.object_id'
        if conditions:
            sql += ' WHERE ' + ' AND '.join(conditions)
        total = self.count_of('SELECT COUNT(*)' + sql, tuple(args), db)
        if not total:
            return 'ничего не найдено'
        rows = self.conn(db).execute(
            'SELECT o.path,d.height,d.column_count,d.error' + sql +
            ' ORDER BY o.path,d.id LIMIT ? OFFSET ?', args + [limit, offset])
        out = [f'{ru_path(p)} — ' + (err or f'{height} × {width}')
               for p, height, width, err in rows]
        out.append('… ' + page_note(total, offset, len(out)))
        return '\n'.join(out)

    def mxl_of(self, path, section='parameters', limit=30, offset=0, db=None):
        """Состав макета по пути объекта. Большой JSON и BLOB остаются в БД."""
        path = self.resolve_path(path, db)
        q = self.conn(db).execute
        doc = q('SELECT d.id,d.source_format,d.height,d.column_count,d.error '
                'FROM mxl_documents d JOIN meta_object o ON o.id=d.object_id '
                'WHERE o.path=?', (path,)).fetchone()
        if not doc:
            return f'табличный макет не найден — {path}'
        did, fmt, height, width, error = doc
        if error:
            return f'ошибка разбора макета {path} — {error}'
        limit, offset = page_limit(limit), page_offset(offset)
        sections = {
            'parameters': ('mxl_parameters',
                           'name,kind,row_index,col_index,'
                           "(SELECT group_concat(a.name, ', ') FROM mxl_area_parameters l "
                           'JOIN mxl_areas a ON a.id=l.area_id WHERE l.parameter_id=t.id)',
                           'row_index,col_index,id'),
            'areas': ('mxl_areas', 'name,kind,begin_row,end_row,begin_col,end_col', 'name,id'),
            'text': ('mxl_text', 'row_index,col_index,language,kind,substr(text,1,500)', 'id'),
        }
        if section not in sections:
            raise UserError('section — parameters, areas или text')
        table, cols, order = sections[section]
        total = q(f'SELECT COUNT(*) FROM {table} WHERE document_id=?', (did,)).fetchone()[0]
        rows = q(f'SELECT {cols} FROM {table} t WHERE document_id=? '
                 f'ORDER BY {order} LIMIT ? OFFSET ?', (did, limit, offset))
        out = [f'{ru_path(path)} ({fmt}, {height} × {width}) — {section}, координаты с нуля']
        out.extend(' | '.join(str(v) if v is not None else '—' for v in row) for row in rows)
        out.append('… ' + page_note(total, offset, len(out) - 1))
        return '\n'.join(out)

    def skd_search(self, text='', features='', limit=20, offset=0, db=None):
        from . import skd_tools
        try:
            return skd_tools.result(skd_tools.search(
                self.conn(db), text, features, page_limit(limit), page_offset(offset)))
        except (ValueError, OSError) as exc:
            raise UserError(str(exc)) from exc

    def skd_read(self, path, section='summary', name=None, dataset=None, variant=None,
                 find=None, limit=25, offset=0, db=None):
        from . import skd_tools
        try:
            return skd_tools.result(skd_tools.read(
                self.conn(db), path, section, name, dataset, variant, find,
                page_limit(limit), page_offset(offset)))
        except (ValueError, OSError) as exc:
            raise UserError(str(exc)) from exc

    def skd_of(self, path, db=None):
        path = self.resolve_path(path, db)
        missing = self._object_missing_note(path, db)
        if missing:
            return missing
        rows = self.conn(db).execute(
            'SELECT q.query FROM skd_query q JOIN meta_object o '
            'ON o.id=q.object_id WHERE o.path=? ORDER BY q.ord',
            (path,)).fetchall()
        if not rows:
            return f'у объекта нет запросов СКД: {path}'
        return ('\n;\n'.join(r[0] for r in rows))[:20000]

    def find_skd(self, mask, limit=10, offset=0, db=None):
        like = f'%{mask}%'
        limit, offset = page_limit(limit), page_offset(offset)
        tables = (' FROM skd_query q JOIN meta_object o ON o.id=q.object_id '
                  'WHERE q.query LIKE ? ')
        total = self.count_of(f'SELECT COUNT(*){tables}', (like,), db)
        if not total:
            return 'ничего не найдено'
        rows = self.conn(db).execute(
            f'SELECT q.id, o.path, q.query{tables}'
            'ORDER BY o.path, q.ord, q.id LIMIT ? OFFSET ?',
            (like, limit, offset)).fetchall()
        out = []
        for rid, path, text in rows:
            pos = text.lower().find(mask.lower())
            snippet = text[max(0, pos - 120):pos + 240].replace('\n', ' ')
            out.append(f'[{rid}] {ru_path(path)} … {snippet} …')
        out.append('… ' + page_note(total, offset, len(rows)))
        return '\n'.join(out)

    def xdto_of(self, path, type=None, db=None):
        """Состав пакета XDTO: пространство имён, импорты, типы и их свойства.

        :param type: имя типа — показать только его (вместе с вложенными)
        """
        path = self.resolve_path(path, db)
        q = self.conn(db).execute
        row = q('SELECT id, type, header_json FROM meta_object WHERE path=?',
                (path,)).fetchone()
        if not row:
            return f'объект не найден: {path}'
        oid = row[0]
        out = [f'{ru_path(path)} — {row[1]}']
        out.extend(header_props.xdto_props(row[1], row[2]))
        imports = [r[0] for r in q(
            'SELECT namespace FROM xdto_import WHERE object_id=? ORDER BY ord',
            (oid,))]
        if imports:
            out.append('Импортирует пространства имён: ' + ', '.join(imports))
        types = q('SELECT id, ord, name, kind, base, base_ns, facets,'
                  ' enum_values FROM xdto_type WHERE object_id=? '
                  'ORDER BY ord, id', (oid,)).fetchall()
        by_id = {t[0]: t for t in types}
        props = {}
        for r in q('SELECT type_id, ord, name, type, lower_bound, upper_bound, '
                   'form, nested_type_id, extra FROM xdto_property '
                   'WHERE object_id=? ORDER BY ord', (oid,)):
            props.setdefault(r[0], []).append(r[1:])
        out.append(f'Типов в пакете: {len(types)}')
        shown = types
        if type is not None:
            wanted = str(type).lower()
            shown = [t for t in types if (t[2] or '').lower() == wanted]
            if not shown:
                out.append(f'тип не найден в пакете: {type}')
        for item in shown:
            out.extend(self._xdto_type_lines(item, props, by_id, ''))
        # свойства, объявленные в самом пакете, вне типов (type_id IS NULL)
        if props.get(None):
            out.append('Свойства пакета (вне типов):')
            out.extend(self._xdto_prop_lines(props[None], props, by_id, '  '))
        text = '\n'.join(out)
        if len(text) > 20000:
            # обрезанный состав пакета не должен выглядеть полным
            text = text[:20000] + ('\n… состав пакета обрезан: уточните тип '
                                   'параметром type= или спросите find_xdto')
        return text

    @staticmethod
    def _xdto_type_lines(item, props, by_id, indent):
        """Строки типа XDTO: заголовок, ограничения, значения, свойства."""
        _tid, _ord, name, kind, base, base_ns, facets, values = item
        head = f'{indent}Тип {name or "(без имени)"} ({kind})'
        if base:
            head += f', базовый {base}' + (f' [{base_ns}]' if base_ns else '')
        out = [head]
        if facets:
            out.append(f'{indent}  ограничения: {facets}')
        if values:
            out.append(f'{indent}  значения: {values}')
        out.extend(McpServer._xdto_prop_lines(props.get(_tid, []), props,
                                              by_id, indent))
        return out

    @staticmethod
    def _xdto_prop_lines(rows, props, by_id, indent):
        """Строки свойств; вложенный анонимный тип — большим отступом."""
        out = []
        for _ord, pname, ptype, lower, upper, form, nested, extra in rows:
            bits = [ptype or ('вложенный тип' if nested is not None
                              else 'тип не указан')]
            if lower:
                bits.append('обязательное')
            if upper == -1:
                bits.append('список')
            if form:
                bits.append('атрибут' if form == 'Attribute' else 'элемент')
            line = f'{indent}  {pname or "(без имени)"}: ' + ', '.join(bits)
            if extra:
                line += f' [{extra}]'
            out.append(line)
            if nested is not None and nested in by_id:
                out.extend(McpServer._xdto_type_lines(by_id[nested], props,
                                                      by_id, indent + '    '))
        return out

    def find_xdto(self, mask, limit=20, offset=0, db=None):
        """Типы и свойства пакетов XDTO, чьё имя содержит mask.

        Список виртуально склеен: сначала все совпавшие типы, потом все
        свойства, поэтому total_count и offset считаются по склейке, а
        страница может начинаться уже со свойств.
        """
        like = f'%{mask}%'
        limit, offset = page_limit(limit), page_offset(offset)
        type_from = (' FROM xdto_type t JOIN meta_object o ON o.id=t.object_id '
                     'WHERE t.name LIKE ? ')
        prop_from = (' FROM xdto_property p JOIN xdto_type t ON t.id=p.type_id '
                     'JOIN meta_object o ON o.id=p.object_id '
                     'WHERE p.name LIKE ? ')
        types_total = self.count_of(f'SELECT COUNT(*){type_from}', (like,), db)
        props_total = self.count_of(f'SELECT COUNT(*){prop_from}', (like,), db)
        total = types_total + props_total
        if not total:
            return f'в пакетах XDTO ничего не найдено по «{mask}»'
        out = []
        if offset < types_total:
            for path, name, base in self.conn(db).execute(
                    f'SELECT o.path, t.name, t.base{type_from}'
                    'ORDER BY o.path, t.ord, t.id LIMIT ? OFFSET ?',
                    (like, limit, offset)):
                out.append(f'{ru_path(path)} — тип {name}'
                           + (f' (базовый {base})' if base else ''))
        if len(out) < limit:
            for path, tname, pname, ptype in self.conn(db).execute(
                    f'SELECT o.path, t.name, p.name, p.type{prop_from}'
                    'ORDER BY o.path, t.ord, p.ord, p.id LIMIT ? OFFSET ?',
                    (like, limit - len(out), max(0, offset - types_total))):
                out.append(f'{ru_path(path)} — {tname}.{pname}'
                           + (f': {ptype}' if ptype else ''))
        out.append('… ' + page_note(total, offset, len(out),
                                    f' (типов {types_total}, '
                                    f'свойств {props_total})'))
        return '\n'.join(out)

    def check_query(self, text, tables=None, db=None):
        from .query_lang import check_query_full
        extra = tables
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except ValueError:
                raise UserError(
                    'tables должен быть JSON-объектом: {имя: {колонка: тип}}')
        if extra is not None and not isinstance(extra, dict):
            raise UserError(
                'tables должен быть объектом: {имя: {колонка: тип}} либо '
                '{имя: [колонки]}')
        errs, unverified = check_query_full(text, self.ctx(db),
                                            extra_tables=extra)
        parts = []
        if errs:
            parts.append('Ошибки:\n' + '\n'.join(ru_text(e) for e in errs))
        elif unverified:
            # неполная проверка — отдельный статус, чтобы OK не воспринимался
            # как «проверено всё» (отзыв LLM 2026-11-13)
            parts.append(
                'PARTIAL: синтаксис корректен, таблицы/поля/цепочки существуют,'
                ' но часть полей НЕ проверена (схема неизвестна)\n\n'
                'Непроверенные поля параметров-таблиц:\n' +
                '\n'.join(f'  {ref}' for ref in unverified) +
                '\n\nПередайте таблицы параметром tables '
                '({имя: {колонка: тип}}), чтобы проверить и их')
        else:
            parts.append('OK: синтаксис корректен, таблицы/поля/цепочки существуют')
        return '\n'.join(parts)

    def check_syntax(self, path=None, code_name='obj', text=None,
                     file_path=None, db=None, semantic=False):
        """Проверка модуля/кода BSL нативным парсером (без платформы и без
        Java/BSL Language Server — язык разбирает confdb.bsl_syntax).

        Три режима:
        - ``text`` — проверить произвольный фрагмент кода или целый модуль
          (то, что агент собирается отдать пользователю);
        - ``file_path`` — проверить локальный файл .bsl/.txt; чтение только
          из каталогов, разрешённых в syntax_check_dirs (~/.confdb/config.json);
        - ``path`` (+``code_name``) — проверить модуль конфигурации из базы:
          полный текст реконструируется из module.body и тел его методов.

        По умолчанию проверяется только СИНТАКСИС (грамматика языка): список
        замечаний с позицией строка:колонка и кодом диагностики (имена
        диагностик BSL Language Server), пусто = корректно.

        ``semantic=True`` добавляет семантические замечания (confdb.bsl_semantic),
        разрешаемые по ЭТОЙ конфигурации (и соседним открытым базам): вызовы
        несуществующих/не-Экспорт методов общих модулей, обращения к
        несуществующим объектам метаданных (Справочники.Х и т.п.), запросы
        внутри модуля (синтаксис + таблицы/поля по базе), клиент-серверные
        конфликты, неиспользуемые локальные переменные, Прервать/Продолжить
        вне цикла, устаревшие и небезопасные глобальные вызовы. Идут отдельной
        секцией ERROR/WARNING/INFO. Имена, которые ни во что не разрешаются
        (платформенный API, атрибуты форм), не флагуются — это заявленная
        граница анализа, а не его ошибка.
        """
        from .bsl_syntax import MAX_DIAGNOSTICS, analyze
        sem_kwargs = {}
        if text is not None:
            source_text = text
            label = 'переданный текст'
        elif file_path:
            source_text, label = _read_bsl_file(file_path)
        else:
            if not path:
                raise UserError('укажите path (и code_name), text либо file_path')
            path = self.resolve_path(path, db)
            conn = self.conn(db)
            row = conn.execute(
                'SELECT m.id, m.body, m.context, o.type, o.name, o.id '
                'FROM module m JOIN meta_object o ON o.id=m.object_id '
                'WHERE o.path=? AND m.code_name=?', (path, code_name)).fetchone()
            if not row or not row[1]:
                return f'модуль не найден: {path} ({code_name})'
            from .bsl_parser import rebuild_module
            methods = [{'kind': k, 'name': n, 'body': b}
                       for k, n, b in conn.execute(
                           'SELECT kind, name, body FROM method '
                           'WHERE module_id=? ORDER BY line_start', (row[0],))]
            source_text = rebuild_module(row[1], methods)
            label = f'{path} ({code_name})'
            o_type, o_name, m_context, o_id = row[3], row[4], row[2], row[5]
            # в модулях объектов реквизиты и табличные части доступны напрямую,
            # без префикса — это неявные имена области видимости; в модулях
            # форм — реквизиты/команды/параметры формы (form_attribute/…)
            extra_scope = set()
            for tbl in ('meta_attribute', 'meta_tabular'):
                for (nm,) in conn.execute(
                        f'SELECT name FROM {tbl} WHERE object_id=?', (o_id,)):
                    if nm:
                        extra_scope.add(nm)
            if (o_type or '').endswith('Form'):
                for tbl in ('form_attribute', 'form_command', 'form_parameter'):
                    for (nm,) in conn.execute(
                            f'SELECT name FROM {tbl} WHERE form_id=?', (o_id,)):
                        if nm:
                            extra_scope.add(nm)
            sem_kwargs = {
                'self_module': o_name if o_type == 'CommonModule' else None,
                'is_form_module': (o_type or '').endswith('Form'),
                'module_context': m_context,
                'extra_scope': frozenset(extra_scope),
            }
        result = analyze(source_text)
        syn = result.diags
        # идентификация проверенного исходника (отзыв LLM 2026-11-13):
        # имя источника, число строк и SHA-256 однозначно фиксируют редакцию
        src_lines = source_text.count('\n') + 1 if source_text else 0
        src_sha = hashlib.sha256(source_text.encode('utf-8')).hexdigest()
        out = [f'Источник: {label} · строк: {src_lines} · SHA-256: {src_sha}']
        if syn:
            out.append(f'Синтаксические ошибки ({len(syn)}) — {label}:')
            for d in syn:
                out.append(f'  {d.line}:{d.col} [{d.code}] {d.message}')
            if result.truncated:
                out.append(f'  … разбор остановлен на {MAX_DIAGNOSTICS} '
                           'сообщениях — исправьте первые ошибки и проверьте '
                           'снова')
        else:
            tail = ''
            if text is None and result.methods:
                tail = f' (методов: {len(result.methods)})'
            out.append(f'OK: синтаксических ошибок нет — {label}{tail}')
        if semantic:
            from .bsl_semantic import analyze_module
            extra = [self.bsl_ctx(a) for a in self.other_aliases(db)]
            stats = {}
            sem = analyze_module(source_text, self.bsl_ctx(db),
                                 extra_ctxs=extra, stats=stats, parsed=result, **sem_kwargs)
            if sem:
                rank = {'ERROR': 0, 'WARNING': 1, 'INFO': 2}
                sem.sort(key=lambda d: (rank.get(d.severity, 3), d.line, d.col))
                out.append('')
                out.append(f'Семантические замечания ({len(sem)}) — {label}:')
                limit = 100
                for d in sem[:limit]:
                    out.append(f'  {d.line}:{d.col} [{d.severity}] {d.code}: '
                               f'{d.message}')
                if len(sem) > limit:
                    out.append(f'  … и ещё {len(sem) - limit} (показаны первые '
                               f'{limit}, порядок ERROR→WARNING→INFO)')
            else:
                out.append('Семантических замечаний нет (в пределах границ ниже).')
            # честные границы анализа (отзыв LLM 2026-11-13): «замечаний нет»
            # не должно читаться как «проверено всё, включая динамику»
            out.append('')
            out.append('Границы семантической проверки:')
            out.append(f"  Число аргументов в прямых вызовах: проверено "
                       f"{stats['args_checked']}, пропущено {stats['args_skipped']}. "
                       "Учитываются обязательные позиции и значения по умолчанию "
                       "у локальных методов и методов общих модулей.")
            if syn:
                out.append('  Из-за ошибок разбора проверка аргументов пропущена.')
            if stats['args_examples']:
                examples = ', '.join(f'{name}() (строка {line})'
                                     for name, line in stats['args_examples'].items())
                out.append(f'  Вызовы с непроверенными аргументами (до 12 примеров): {examples}')
            out.append('  Не проверено существование локальной процедуры или функции, '
                       'если её объявления нет в переданном коде. Опечатка в имени '
                       'общего модуля может остаться незамеченной.')
            out.append('  Не проверяются типы аргументов. Подсчёт пропускается, '
                       'если сигнатура неоднозначна или состав параметров либо '
                       'аргументов зависит от препроцессора. Вызовы через цепочки '
                       'свойств, индексы и результаты других вызовов в счётчик '
                       'прямых вызовов не входят.')
            out.append(f"  методов: {stats.get('methods', 0)}; запросов встроенных: "
                       f"{stats.get('queries_checked', 0)} проверено, "
                       f"{stats.get('queries_skipped', 0)} пропущено "
                       '(шаблоны/обрывки); непроверенных полей параметров: '
                       f"{stats.get('query_unverified', 0)}")
            out.append(f"  динамических Вычислить/Выполнить: "
                       f"{stats.get('dynamic_eval', 0)} — их содержимое "
                       'статически не разрешается')
            out.append('  не проверяется: платформенный API (типы/методы/свойства'
                       ' — syntax_search/syntax_card), атрибуты форм вне модуля'
                       ' формы, динамически собираемые имена и запросы')
        return '\n'.join(out)

    def sql(self, query, db=None):
        stripped = _sql_rewrite(query).strip().rstrip(';')
        head = stripped.upper()
        if not (head.startswith('SELECT') or head.startswith('WITH')):
            raise UserError('разрешены только SELECT/WITH (read-only)')
        if ' LIMIT ' not in head:
            stripped += ' LIMIT 200'
        cur = self.conn(db).execute(stripped)
        cols = [c[0] for c in cur.description] if cur.description else []
        rows = cur.fetchall()
        if not rows:
            return '(пусто)'
        out = [' | '.join(cols)]
        for row in rows:
            cells = []
            for v in row:
                s = str(v)
                cells.append(s[:120] + ('…' if len(s) > 120 else ''))
            out.append(' | '.join(cells))
        return '\n'.join(out)

    # -- управление базами ---------------------------------------------------
    def cfg_props(self, alias):
        """Свойства конфигурации базы; разбираются один раз и кэшируются.

        Заголовок корня большой (у УНФ ~4 МБ из-за списка versions), поэтому
        повторный разбор на каждый db_list/configuration_info не делается.
        """
        info = self.dbs[alias]
        if info.get('cfg') is None:
            row = info['conn'].execute(
                'SELECT type, type_ru, name, header_json FROM meta_object '
                'WHERE parent_id IS NULL ORDER BY id LIMIT 1').fetchone()
            props = header_props.config_props(row[3]) if row else {}
            if row:
                props.setdefault('name', row[2])
                props['root_type'] = row[0]
                props['root_type_ru'] = row[1]
            src = _source_row(info['conn'])
            # путь исходника нужен для типа файла: .erf и .epf дают один
            # и тот же root_type, различает их только расширение
            props['source_file'] = src.get('file')
            props['source_sha256'] = src.get('file_sha256')
            props['source_size'] = src.get('file_size')
            info['cfg'] = props
        return info['cfg']

    def cfg_summary(self, alias):
        """(имя конфигурации, строка свойств) базы — коротко для db_list."""
        props = self.cfg_props(alias)
        kind, ext = header_props.kind_of(props.get('root_type'),
                                         props.get('root_type_ru'),
                                         props.get('source_file'))
        bits = []
        if kind:
            bits.append(f'{kind} ({ext})' if ext else kind)
        bits.append(props.get('version') or 'версия не указана')
        compat = header_props.compatibility_short(props.get('root_type'),
                                                  props.get('compatibility'))
        if compat:
            bits.append(f'режим совместимости {compat}')
        if props.get('name_prefix'):
            bits.append(f'префикс имён {props["name_prefix"]}')
        if props.get('source_sha256'):
            # короткий отпечаток исходника: по нему видно, что две открытые базы
            # собраны из одного и того же файла; полный — в configuration_info
            bits.append(f'SHA-256 {props["source_sha256"][:16]}…')
        return props.get('name') or '?', '; '.join(bits)

    # -- синтакс-помощник платформы (syntax.db из "confdb hbk build") --------
    # Отдельная база ЗНАНИЯ ПЛАТФОРМЫ (встроенная документация 1С: методы
    # глобального контекста, типы и их члены, поля системных таблиц) — не
    # база знаний конфигурации, поэтому открывается помимо реестра dbs и
    # не участвует в группах/fan-out/проверке ревизии схемы confdb.

    def attach_syntax_db(self, path):
        """Подключить базу синтакс-помощника (read-only).

        Кэш имён и множества родителей грузится сразу: база статична — её
        не обновляют при живом сервере (в отличие от баз конфигурации).
        """
        from .hbk import query as hbk_query
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise UserError(f'файл базы синтакс-помощника не найден: {path}')
        try:
            conn = hbk_query.open_syntax_db(path)
        except ValueError as err:
            raise UserError(str(err))
        except sqlite3.OperationalError as err:
            raise UserError(f'не удалось открыть базу синтакс-помощника: {err}')
        platform = None
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='platform'").fetchone()
            platform = row[0] if row else None
        except sqlite3.Error:
            pass
        self.syntax = {'path': path, 'conn': conn, 'platform': platform,
                       'names': hbk_query.load_name_cache(conn),
                       'manager_methods': hbk_query.manager_method_cards(conn),
                       'parents': hbk_query.parents_with_children(conn)}
        return path

    def _syntax(self):
        """Подключённый синтакс-помощник либо внятная ошибка инструмента."""
        if not self.syntax:
            raise UserError(
                'синтакс-помощник не подключён: запустите сервер с ключом '
                '--syntax-db <путь к syntax.db> (база собирается командой '
                '"confdb hbk build <каталог .hbk> --db syntax.db") либо '
                'пропишите путь ключом syntax_db в ~/.confdb/config.json')
        return self.syntax

    def _syntax_header(self, syn):
        platform = f' — {syn["platform"]}' if syn['platform'] else ''
        return (f'=== синтакс-помощник 1С{platform} '
                f'({os.path.basename(syn["path"])}) ===')

    @_synchronized
    def syntax_search(self, query=None, limit=None):
        """Нечёткий поиск тем синтакс-помощника (RU/EN имена, опечатки)."""
        from .hbk import query as hbk_query
        syn = self._syntax()
        if not query or not str(query).strip():
            raise UserError('пустой запрос: укажите текст — часть RU/EN имени '
                            'или слово из описания (например, «транзакц» или '
                            '«BeginTransaction»)')
        limit = page_limit(limit or 20)
        conn = syn['conn']
        res = hbk_query.search(conn, str(query), limit, syn['names'])
        ids = [tid for tid, _, _ in res]
        rows = hbk_query.fetch_brief(conn, ids)
        out = [self._syntax_header(syn),
               f'По запросу «{query}» найдено тем: {len(rows)}']
        if rows:
            out.append(hbk_query.format_results(rows, syn['parents']))
            out.append('карточка темы: syntax_card(id=…); дети темы: '
                       'syntax_children(id=…)')
        else:
            out.append('ничего не найдено — попробуйте короче, по-английски '
                       '(BeginTransaction) или по части слова (Транзакц)')
        return '\n'.join(out)

    @_synchronized
    def syntax_card(self, id=None):
        """Полная карточка темы синтакс-помощника: сигнатуры, параметры,
        доступность, описание, пример, ссылки."""
        from .hbk import query as hbk_query
        syn = self._syntax()
        if id is None:
            raise UserError('нужен id темы — из syntax_search либо из отметки '
                            '«(id=N)» в текстах карточек')
        topic = hbk_query.topic_full(syn['conn'], int(id))
        if topic is None:
            raise UserError(f'тема id={id} не найдена в синтакс-помощнике')
        return self._syntax_header(syn) + '\n' + hbk_query.format_topic(topic)

    @_synchronized
    def syntax_children(self, id=None):
        """Дети темы синтакс-помощника (без id — два корня дерева)."""
        from .hbk import query as hbk_query
        syn = self._syntax()
        conn = syn['conn']
        tid = None if id is None else int(id)
        row = None
        if tid is not None:
            row = conn.execute('SELECT name_ru, kind FROM topics WHERE id=?',
                               (tid,)).fetchone()
            if row is None:
                raise UserError(f'тема id={tid} не найдена в синтакс-помощнике')
        kids = hbk_query.children_of(conn, tid)
        out = [self._syntax_header(syn)]
        if tid is None:
            out.append('Корни дерева синтакс-помощника:')
        else:
            out.append(f'Дети «{row[0]}» [{row[1]}] ({len(kids)}):')
        if kids:
            out.append(hbk_query.format_results(kids, syn['parents'],
                                                show_parent=False))
        else:
            out.append('(потомков нет)')
        return '\n'.join(out)

    @_synchronized
    def _syntax_status(self):
        """Строка db_list: состояние синтакс-помощника платформы.

        LLM должен видеть доступность syntax_* ЗАРАНЕЕ, а не узнавать о ней
        из ошибки первого вызова (отзыв 2026-11-10): подключён — версия
        платформы и число тем, не подключён — как подключить (пути-
        плейсхолдеры: конкретный syntax.db у каждого свой).
        """
        if not self.syntax:
            return ('Синтакс-помощник платформы: НЕ подключён — '
                    'syntax_search/syntax_card/syntax_children не работают. '
                    'Подключение: перезапустить сервер с --syntax-db <путь к '
                    'syntax.db> либо прописать тот же путь ключом syntax_db в '
                    '~/.confdb/config.json; syntax.db собирается из файла '
                    'справки платформы: confdb hbk unpack <shcntx_ru.hbk из '
                    'bin платформы> -o <каталог>, затем confdb hbk build '
                    '<каталог> --db syntax.db.')
        topics = None
        try:
            topics = self.syntax['conn'].execute(
                'SELECT COUNT(*) FROM topics').fetchone()[0]
        except sqlite3.Error:
            pass
        platform = self.syntax.get('platform')
        ver = platform or '1С'  # meta.platform уже содержит «1С:Предприятие …»
        count = f', тем: {topics}' if topics else ''
        return (f'Синтакс-помощник платформы: подключён — {ver}{count} '
                f'({self.syntax["path"]})')

    def db_list(self):
        syntax_line = self._syntax_status()
        if not self.dbs:
            return (f'нет открытых баз — откройте через db_open'
                    f'\n{syntax_line}')
        out = []
        for alias, info in self.dbs.items():
            nobj, nmod, nmeth = self.db_stats(alias)
            mark = '*' if alias == self.active else ' '
            groups = self.groups_of(alias)
            tail = f' [в группах: {", ".join(groups)}]' if groups else ''
            out.append(f'{mark} {alias} — {info["path"]} '
                       f'(объектов: {nobj}, модулей: {nmod}, '
                       f'методов: {nmeth}, {schema_mark(info["schema"])}){tail}')
            note = schema_note(info['schema'])
            if note:
                # паспорт конфигурации читает source, состав которой зависит от
                # ревизии: устаревшая база получает только команду пересборки
                out.append(f'    {note}')
                continue
            name, meta = self.cfg_summary(alias)
            out.append(f'    {name}: {meta} (configuration_info — подробно)')
        if len(self.dbs) > 1 or len(self.groups) > 1:
            out.append('Открыто несколько баз/групп — указывайте цель явно: '
                       'db=<алиас> или group=<имя> (по всем — db=\'*\'/group=\'*\'). '
                       'Активная (*) отвечает только на запросы без db/group.')
        out.append(syntax_line)
        return 'Открытые базы (* — активная):\n' + '\n'.join(out)

    def db_open(self, path, alias=None):
        alias = self.open_db(path, alias)
        nobj, nmod, nmeth = self.db_stats(alias)
        note = self.outdated(alias)
        return (f'база открыта: {alias} — {self.dbs[alias]["path"]} '
                f'(объектов: {nobj}, модулей: {nmod}, методов: {nmeth}, '
                f'{schema_mark(self.dbs[alias]["schema"])}); сделана активной'
                + (f'\n{note}' if note else ''))

    def db_use(self, alias):
        alias = self._alias(alias)
        self.active = alias
        return f'активная база: {alias} — {self.dbs[alias]["path"]}'

    def db_close(self, alias=None):
        alias = self.close_db(alias)
        if not self.dbs:
            return f'база {alias} закрыта; открытых баз не осталось'
        return f'база {alias} закрыта; активная: {self.active}'

    # -- инструменты групп ---------------------------------------------------
    def group_create(self, name):
        name = self.create_group(name)
        return f'группа создана: {name}'

    def group_add_db(self, group, db):
        group_name, alias = self.add_db_to_group(group, db)
        return f'база {alias} добавлена в группу {group_name}'

    def group_remove_db(self, group, db):
        group_name, alias = self.remove_db_from_group(group, db)
        return f'база {alias} удалена из группы {group_name}'

    def group_list(self):
        groups = self.list_groups()
        if not groups:
            return ('нет созданных групп — создайте через group_create; '
                    'открытые базы перечисляет db_list')
        out = []
        for g in groups:
            mark = g['mark']
            out.append(f'{mark} {g["name"]} ({len(g["databases"])} баз):')
            for db_info in g['databases']:
                out.append(f'    {db_info}')
        out.append('Запрос по одной группе — параметр group=<имя> '
                   '(инструмент выполнится по всем её базам), по всем группам '
                   'сразу — group=\'*\'. Без group работает только активная '
                   'база (* в db_list), а не вся активная группа.')
        return 'Группы баз (* — активная):\n' + '\n'.join(out)

    def group_use(self, group):
        group_name = self.use_group(group)
        dbs = [a for a in self.groups[group_name] if a in self.dbs]
        line = f'активная группа: {group_name} (баз: {len(dbs)})'
        if self.active:
            line += f'; активная база: {self.active}'
        return line + (f'. Без group инструменты работают только с активной '
                       f'базой; запрос по всей группе — group={group_name}')

    def group_close(self, group):
        group_name = self.close_group(group)
        if not self.groups:
            return f'группа {group_name} удалена; групп не осталось'
        return f'группа {group_name} удалена; активная: {self.active_group}'


# Категории ошибок инструмента: клиенту нужен понятный код, а не «Unknown».
LOCKED_RE = re.compile(r'lock|busy', re.I)
RETRY_DELAY = 0.05


def error_text(err):
    """'ошибка [КАТЕГОРИЯ]: сообщение' — категория по типу исключения.

    Отдельно выделена занятая база (SQLITE_BUSY/locked): она транзитна, и
    вызывающая сторона может повторить запрос.
    """
    if isinstance(err, sqlite3.OperationalError):
        low = str(err).lower()
        if LOCKED_RE.search(low):
            code = 'DB_LOCKED'
        elif 'no such' in low:
            code = 'DB_SCHEMA'
        else:
            code = 'DB_ERROR'
    elif isinstance(err, sqlite3.Error):
        code = 'DB_ERROR'
    elif isinstance(err, TypeError):
        code = 'BAD_ARGS'
    elif isinstance(err, UserError):
        code = 'BAD_REQUEST'
    elif isinstance(err, ValueError):
        # голый ValueError — внутренняя ошибка (распаковка, разбор), а не
        # неверный запрос пользователя
        code = 'INTERNAL'
    elif isinstance(err, OSError):
        code = 'IO_ERROR'
    else:
        code = 'INTERNAL'
    detail = f'{type(err).__name__}: {err}' if code == 'INTERNAL' else str(err)
    return f'ошибка [{code}]: {detail}'


def format_diagnostic(tool_name, alias, err, server=None):
    """Единый формат диагностики отказа: инструмент, база, причина, что сделать.

    Возвращает многострочный текст:
      инструмент: <имя>
      база: <алиас> (<путь>)
      ошибка [КАТЕГОРИЯ]: <сообщение>
      что сделать: <рекомендация>

    Если server передан, добавляет путь базы. Если ошибка — schema_note,
    добавляет команду пересборки.
    """
    lines = [f'инструмент: {tool_name}']
    if server and alias in server.dbs:
        path = server.dbs[alias]['path']
        lines.append(f'база: {alias} ({path})')
    else:
        lines.append(f'база: {alias}')
    lines.append(error_text(err))
    # рекомендация по категории
    if isinstance(err, sqlite3.OperationalError):
        low = str(err).lower()
        if LOCKED_RE.search(low):
            lines.append('что сделать: база занята, повторите запрос через несколько секунд')
        elif 'no such' in low:
            lines.append('что сделать: таблица или колонка не найдена — пересоберите базу (confdb extract --force)')
        else:
            lines.append('что сделать: проверьте целостность базы данных')
    elif isinstance(err, TypeError):
        lines.append('что сделать: проверьте параметры вызова инструмента')
    elif isinstance(err, ValueError):
        lines.append('что сделать: проверьте запрос (алиас базы, имя объекта, синтаксис)')
    else:
        lines.append('что сделать: обратитесь к документации или сообщите об ошибке')
    return '\n'.join(lines)


# Ревизия схемы базы знаний: writer штампует её в PRAGMA user_version, сервер
# читает базы только своей ревизии. Подстраиваться под каждую старую колонку
# он не должен (решение пользователя 2026-10-08): устаревшая база получает
# отказ с командой пересборки, и инструменты не падают ошибкой схемы посреди
# запроса. Базы, собранные до появления штампа, имеют user_version = 0.
OUTDATED_DB = ('база устарела: ревизия схемы {have}, сервер работает с {want}'
               ' — пересобрать: confdb extract <файл> --db <база> --force'
               ' (миграции нет: новые колонки заполняются только из исходника)')
UNSTAMPED_DB = ('база собрана извлекателем без штампа ревизии схемы (до'
                ' 2026-10-08), сервер работает с ревизией {want} — пересобрать:'
                ' confdb extract <файл> --db <база> --force')
NEWER_DB = ('база собрана более новым извлекателем: ревизия схемы {have},'
            ' сервер работает с {want} — обновите 1confdb-knw')


def schema_note(have):
    """Отказ для базы чужой ревизии схемы; None — если ревизия своя."""
    if have == SCHEMA_VERSION:
        return None
    if have > SCHEMA_VERSION:
        return NEWER_DB.format(have=have, want=SCHEMA_VERSION)
    if not have:
        return UNSTAMPED_DB.format(want=SCHEMA_VERSION)
    return OUTDATED_DB.format(have=have, want=SCHEMA_VERSION)


def schema_mark(have):
    """Короткая отметка ревизии для db_list и TUI: 'схема 6' / 'схема 5 — устарела…'."""
    if have == SCHEMA_VERSION:
        return f'схема {have}'
    label = str(have) if have else 'не отмечена'
    tail = 'устарела' if have < SCHEMA_VERSION else 'новее сервера'
    return f'схема {label} — {tail} (сервер ждёт {SCHEMA_VERSION})'


def call_with_retry(fn, *args, **kwargs):
    """Вызов инструмента с повтором, если база оказалась занята."""
    for attempt in range(3):
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as err:
            if attempt == 2 or not LOCKED_RE.search(str(err)):
                raise
            time.sleep(RETRY_DELAY * (attempt + 1))


def _db_header(server, alias, groups=None):
    """Заголовок секции ответа: '=== группа X / база Y (путь) ==='.

    `groups=None` — назвать группы, в которые база входит: деление на группы
    должно быть видно и в ответе на запрос к одной базе. `groups=[]` — не
    называть (секция уже идёт под заголовком группы).
    """
    names = server.groups_of(alias) if groups is None else list(groups)
    if len(names) == 1:
        prefix = f'группа {names[0]} / '
    elif names:
        prefix = f'группы {", ".join(names)} / '
    else:
        prefix = ''
    return f'=== {prefix}база {alias} ({server.dbs[alias]["path"]}) ==='


def _failure_note(err):
    """Отметка об отказе базы внутри её секции: категория + что делать.

    Занятая база помечается транзитной: тот же запрос может пройти повторно.
    """
    note = error_text(err)
    if isinstance(err, sqlite3.OperationalError) and LOCKED_RE.search(str(err)):
        note += ' — база была занята, запрос можно повторить'
    return note


class FanoutError(Exception):
    """Групповой вызов, в котором отказали ВСЕ базы: текст секций + isError."""


# чтение локальных BSL-файлов для check_syntax(file_path=…): только каталоги
# из syntax_check_dirs (~/.confdb/config.json) — сервер read-only, чтение
# произвольных файлов было бы расширением поверхности (отзыв LLM 2026-11-13)
_BSL_FILE_EXTS = ('.bsl', '.txt')
_BSL_FILE_MAX = 10 * 1024 * 1024


def _read_bsl_file(file_path):
    """(текст, метка) локального BSL-файла из разрешённого каталога.

    Кодировка: UTF-8 (с BOM или без), при неудаче — cp1251 (выгрузки
    конфигуратора встречаются в обеих). Путь нормализуется ДО проверки
    вхождения в разрешённый каталог, чтобы «..» не выводил наружу.
    """
    dirs = load_config().get('syntax_check_dirs') or []
    if not isinstance(dirs, list) or not dirs:
        raise UserError(
            'чтение локальных файлов не настроено: добавьте разрешённые '
            'каталоги в syntax_check_dirs файла ~/.confdb/config.json '
            '(список путей) либо передайте text')
    path = os.path.abspath(os.path.normpath(str(file_path)))
    allowed = [os.path.abspath(os.path.normpath(str(d)))
               for d in dirs if d]
    if not any(path == d or path.startswith(d + os.sep) for d in allowed):
        raise UserError(
            f'каталог файла не разрешён для проверки: {path} — добавьте его '
            'в syntax_check_dirs (~/.confdb/config.json)')
    if not os.path.isfile(path):
        raise UserError(f'файл не найден: {path}')
    if os.path.splitext(path)[1].lower() not in _BSL_FILE_EXTS:
        raise UserError('для проверки разрешены файлы .bsl и .txt')
    if os.path.getsize(path) > _BSL_FILE_MAX:
        raise UserError('файл слишком большой для проверки (лимит 10 МБ)')
    with open(path, 'rb') as fh:
        raw = fh.read()
    try:
        content = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        content = raw.decode('cp1251')
    return content, path


def _outline_exclude(body, mask):
    """Убирает из outline методы, чьё имя содержит маску (например «_old»).

    Outline хранит сигнатуры без тел; сигнатура может занимать несколько
    строк (баланс скобок), перед ней — директивы &НаКлиенте/… — их тоже
    убираем. В конце — пометка, сколько методов скрыто (отзыв LLM 2026-11-13).
    """
    from .bsl_parser import RE_METHOD
    needle = mask.lower()
    lines = body.splitlines()
    out = []
    i, n, hidden = 0, len(lines), 0
    while i < n:
        m = RE_METHOD.match(lines[i])
        if m and needle in m.group('name').lower():
            depth = lines[i].count('(') - lines[i].count(')')
            t = i
            while depth > 0 and t + 1 < n:
                t += 1
                depth += lines[t].count('(') - lines[t].count(')')
            while out and out[-1].lstrip().startswith('&'):
                out.pop()
            hidden += 1
            i = t + 1
            continue
        out.append(lines[i])
        i += 1
    if hidden:
        out.append(f'// скрыто методов по фильтру «{mask}»: {hidden}')
    return '\n'.join(out)


def _fanout_call(server, fn, alias, call_args, groups, state, use_db=True):
    """Секция одной базы группового вызова; отказ базы не прерывает обход.

    `state` — alias -> «база отказала»: по нему итог считает отказавшие базы.
    База может входить в несколько групп и тогда вызывается не один раз —
    состояние записывается одно, и отказ перевешивает удачный ответ.
    `use_db=False` — вызов не читает базу знаний (чистый синтаксис текста),
    ревизия схемы его не блокирует.
    """
    try:
        part = server.outdated(alias) if use_db else None
        if part is None:
            part = call_with_retry(fn, server, **call_args)
        failed = False
    except Exception as err:  # noqa: BLE001 — отказ базы, не сервера
        part = _failure_note(err)
        failed = True
    state[alias] = state.get(alias, False) or failed
    return _db_header(server, alias, groups) + '\n' + part


def _fanout_answer(parts, state):
    """Секции группового вызова + итоговая строка о числе отказавших баз.

    Частичный ответ остаётся обычным текстом: помеченный isError, клиент
    выбросил бы его вместе с годными секциями остальных баз. Строка «баз с
    ошибкой N из M» не даёт принять частичный ответ за полный, а когда
    отказали все базы, ответ всё-таки становится ошибкой вызова.
    """
    failed = [alias for alias, bad in state.items() if bad]
    if not failed:
        return '\n\n'.join(parts)
    text = '\n\n'.join(parts + [
        f'баз с ошибкой {len(failed)} из {len(state)}: ' + ', '.join(failed)])
    if len(failed) == len(state):
        raise FanoutError(text)
    return text


class Tool:
    def __init__(self, name, description, schema, fn):
        self.name = name
        self.description = description
        self.schema = schema
        self.fn = fn

    def spec(self):
        return {'name': self.name, 'description': self.description,
                'inputSchema': self.schema}

    def uses_db(self, args):
        """Нужна ли вызову база знаний (и проверка ревизии её схемы).

        check_syntax с переданным text или локальным file_path и без semantic
        проверяет грамматику языка нативным парсером — база и её ревизия ни
        при чём (отзыв LLM 2026-11-13: схема 9 блокировала даже чистый
        синтаксис). С semantic или path база нужна — гейт остаётся.
        """
        if self.name == 'check_syntax':
            has_source = (args.get('text') is not None
                          or args.get('file_path') is not None)
            return not has_source or bool(args.get('semantic'))
        return True

    def run(self, server, **args):
        # приведение аргументов по схеме: неверный ввод ловится на границе
        # как BAD_ARGS, а не голым ValueError внутри инструмента (тот теперь
        # трактуется как INTERNAL)
        for key, prop in self.schema.get('properties', {}).items():
            if key in args and prop.get('type') == 'integer':
                try:
                    args[key] = int(args[key])
                except (TypeError, ValueError):
                    raise TypeError(
                        f'аргумент {key} должен быть целым числом, '
                        f'получено {args[key]!r}')
        # Поддержка групп: приоритет group > db > active_group > active
        group = args.get('group')
        db = args.get('db')
        body_only = self.name == 'get_method' and args.get('body_only', False)
        if not isinstance(body_only, bool):
            raise TypeError('body_only должен быть логическим значением')
        if body_only and (group or db == '*'):
            raise UserError('Для body_only выберите одну базу через db=<алиас> '
                            'или используйте активную базу.')

        # Инструменты управления группами не используют fan-out
        is_group_management = self.name.startswith('group_')
        # Инструменты управления базами и группами идут мимо проверки ревизии
        # схемы: они не читают таблицы конфигурации, а db_list сам печатает
        # ревизию каждой базы и отметку «устарела»
        is_management = is_group_management or self.name.startswith('db_')

        # group='*' — fan-out по всем группам
        if group == '*' and 'group' in self.schema.get('properties', {}) and not is_group_management:
            if not server.groups:
                raise UserError('нет созданных групп — создайте через group_create')
            parts = []
            state = {}
            for group_name, db_aliases in server.groups.items():
                group_parts = []
                for alias in db_aliases:
                    if alias in server.dbs:
                        # Убираем group из args, т.к. методы не принимают этот параметр
                        call_args = {k: v for k, v in args.items() if k != 'group'}
                        call_args['db'] = alias
                        group_parts.append(_fanout_call(
                            server, self.fn, alias, call_args, [], state,
                            use_db=self.uses_db(call_args)))
                if group_parts:
                    parts.append(f'=== группа {group_name} ===\n' + '\n\n'.join(group_parts))
            if not parts:
                raise UserError('группы не содержат открытых баз')
            return _fanout_answer(parts, state)

        # Конкретная группа — fan-out по её базам
        if group and 'group' in self.schema.get('properties', {}) and not is_group_management:
            db_aliases = server.get_group_dbs(group)
            if not db_aliases:
                raise UserError(f'группа {group} пуста — добавьте базы через group_add_db')
            parts = []
            state = {}
            for alias in db_aliases:
                if alias in server.dbs:
                    # Убираем group из args, т.к. методы не принимают этот параметр
                    call_args = {k: v for k, v in args.items() if k != 'group'}
                    call_args['db'] = alias
                    parts.append(_fanout_call(server, self.fn, alias, call_args,
                                              [group], state,
                                              use_db=self.uses_db(call_args)))
            if not parts:
                raise UserError(f'группа {group} не содержит открытых баз')
            return _fanout_answer(parts, state)

        # db='*' — выполнить инструмент по всем открытым базам сразу
        if db == '*' and 'db' in self.schema.get('properties', {}):
            parts = []
            state = {}
            for alias in server.dbs:
                parts.append(_fanout_call(server, self.fn, alias,
                                          dict(args, db=alias), None, state,
                                          use_db=self.uses_db(args)))
            if not parts:
                raise UserError('нет открытых баз — укажите путь в db_open')
            return _fanout_answer(parts, state)

        # Обычный запрос к одной базе
        props = self.schema.get('properties', {})
        has_db = 'db' in props
        if not is_management and self.uses_db(args):
            # ревизия схемы проверяется ДО запроса: база чужой ревизии не
            # читается вовсе, и ответ велит пересобрать её вместо того чтобы
            # упасть ошибкой схемы на отсутствующей таблице или колонке
            for key in ('db', 'db_left', 'db_right', 'extension_db',
                        'base_db', 'base_db_new', 'diff_db'):
                if key not in props:
                    continue
                alias = server._alias(args.get(key))
                note = server.outdated(alias)
                if note:
                    if body_only:
                        raise UserError(f'{alias}: {note}')
                    return (_db_header(server, alias) + '\n' + note) if has_db \
                        else f'{alias}: {note}'
        result = call_with_retry(self.fn, server, **args)

        # Если у инструмента есть параметр db — добавляем заголовок с идентификатором базы
        if has_db and not body_only:
            alias = server._alias(args.get('db'))  # разрешает None → активная база
            return _db_header(server, alias) + '\n' + result

        return result


def _schema(props, required=()):
    return {'type': 'object', 'properties': props, 'required': list(required)}


_STR = {'type': 'string'}
_INT = {'type': 'integer'}
_BOOL = {'type': 'boolean'}
_DB = {'type': 'string',
       'description': 'Alias of the knowledge base to query INSTEAD of the '
                      'active one (see db_list). Omit to use the active base. '
                      "Special value '*': run the tool on EVERY open base at "
                      'once; the answer comes back sectioned per base — note '
                      'that it ignores the group division, so use group=* '
                      'when the bases must stay separated by group.'}
_GROUP = {'type': 'string',
          'description': 'Name of the configuration group to query SEPARATELY '
                         'from the other open groups (group_list names them). '
                         'A group bundles related databases (main config + '
                         'extensions + processors). When specified, the tool '
                         'runs on ALL databases of that group and the answer '
                         'is sectioned per database, each section headed with '
                         "the group and the base. Special value '*': run on "
                         'every group at once, keeping the groups apart. Takes '
                         'priority over the db parameter; when omitted, only '
                         'the ACTIVE base is queried (not the whole group).'}
_LIMIT = {'type': 'integer',
          'description': 'Page size, 1..200. When the search has more hits '
                         'than one page, read the next page with offset '
                         'instead of raising limit.'}
_OFFSET = {'type': 'integer',
           'description': 'Hits of the SAME search to skip, i.e. the start of '
                          'the page (default 0 = the first page). The answer '
                          'ends with the total hit count, the range shown and '
                          'the offset to pass for the next page; the order of '
                          'hits is stable, so pages never overlap or skip.'}
_FORMAT = {'type': 'string', 'enum': ['text', 'json'],
           'description': 'Output format: "text" (default, human-readable) '
                          'or "json" (structured JSON envelope with db metadata,'
                          ' completeness counters and pagination limits).'}

TOOLS = [
    Tool('find_objects',
         'Search metadata objects by name or path substring. Returns '
         "configurator-style dotted paths ('Справочник.Имя') with Russian and "
         'English type labels. First step for anything: locate '
         'справочник/документ/регистр by its Russian name.',
         _schema({'mask': _STR, 'type': _STR, 'limit': _LIMIT,
                  'offset': _OFFSET, 'db': _DB, 'group': _GROUP}, ('mask',)),
         McpServer.find_objects),
    Tool('object_card',
         "Full 'passport' of one object in a single call: type, header "
         'attributes with types, tabular sections with their fields, the event '
         'subscriptions the platform fires on this object, modules, '
         'SKD query count, forward/reverse references. For an '
         'EventSubscription: its event, handler module.method and source '
         'objects; for an ExchangePlan: the objects it synchronizes. '
         'Use right after find_objects. LARGE cards: sections=<comma list> '
         'returns only the chosen parts (attrs, tabulars, enum, forms, props, '
         'api, predefined, subscriptions, modules, children, skd, xdto, refs; '
         'the header passport always prints); limit/offset paginate the fields '
         'of each tabular section AND the source list of an EventSubscription '
         '(so a long source list can be read fully). source=<object path '
         "substring> filters a subscription's sources and states whether that "
         'object is in the subscription. For HTTP services the api section lists '
         'each route (verb, URL template, handler) and the module methods NOT '
         'bound to any route. The attrs section also lists the PLATFORM STANDARD '
         'attributes that actually apply to this object (for a catalog: Ссылка, '
         'Код, Наименование, Родитель, ЭтоГруппа, Владелец, ПометкаУдаления, '
         'Предопределенный, ИмяПредопределенныхДанных; for a document: Номер, '
         'Дата, Проведен…), derived from the header settings — a catalog with '
         'code length 0 has NO Код attribute and the card says so explicitly. '
         'Never assume Код/Наименование/Номер always exist: read them from this '
         'line, not from general 1C knowledge.',
         _schema({'path': _STR, 'sections': _STR, 'limit': _INT, 'offset': _INT,
                  'source': _STR,
                  'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.object_card),
    Tool('object_tree',
         "Browse the metadata tree 'as in the configurator' (subsystems, "
         'nested forms/commands). path empty = configuration root.',
         _schema({'path': _STR, 'depth': _INT, 'db': _DB, 'group': _GROUP}),
         McpServer.object_tree),
    Tool('find_field',
         'Reverse search: which objects contain a field/tabular-section field '
         'with this name. Use to discover join paths between tables.',
         _schema({'name': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP}, ('name',)),
         McpServer.find_field),
    Tool('refs_of',
         "Reference links of an object via attribute types: forward ('on what "
         "it references') and reverse ('who references it') — impact analysis. "
         'limit/offset page each of the two lists separately.',
         _schema({'path': _STR, 'direction': _STR, 'limit': _LIMIT,
                  'offset': _OFFSET, 'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.refs_of),
    Tool('role_rights',
         'Explicit rights of ONE role (from Role.0.c1brace): a line per target — '
         'the object itself, one of its attributes / tabular-section fields, or '
         'one of its tabular sections — with the rights set on it and their '
         'record-level restriction (RLS) text, plus the role RLS templates. '
         'Storage is SPARSE: a target absent from the answer means the right is '
         'NOT SET for this role, never "denied". A right is named by the first 8 '
         'hex chars of its platform uuid and its value is printed exactly as '
         'stored (1 or -1): the configuration holds no right names, so do not '
         'present them as "Чтение"/"Запись" — the dictionary is not confirmed. '
         'Says "данные недоступны" (with the reason) when the rights file could '
         'not be read, which is NOT the same as an empty list. Pages targets.',
         _schema({'role': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP, 'full': _BOOL,
                  'format': _FORMAT}, ('role',)),
         McpServer.role_rights),
    Tool('object_rights',
         'Which roles carry explicit rights on an OBJECT — its attributes, '
         'tabular-section fields and tabular sections included, because they '
         'belong to the same object. One line per role with its targets and '
         'rights (same sparse rule, same uuid/value caveat as role_rights). Pass '
         'role to see one role-object pair in full. The answer also names how '
         'many roles have UNREADABLE rights files: they are missing from the '
         'list for that reason, not because they deny access. Use it for access '
         'analysis ("who can work with this catalog"). Pages roles.',
         _schema({'path': _STR, 'role': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP, 'full': _BOOL,
                  'format': _FORMAT}, ('path',)),
         McpServer.object_rights),
    Tool('effective_rights',
         'Effective (combined) rights of SEVERAL roles on an object or across '
         'the whole configuration. For each target (object, its attribute, '
         'tabular section field, or tabular section) and each right — shows '
         'which roles carry it. Storage is SPARSE: absence of a record means '
         'the right is NOT SET, never "denied". Roles with parsed=0 (unreadable '
         'rights file) are counted as incomplete input. Values (1/-1) are '
         'printed as-is — the platform dictionary of 66 right kinds is NOT '
         'confirmed. Pass full=True to lift RLS text truncation. Boundary of '
         'static analysis: privileged mode (ПривилегированныйРежим), '
         'programmatic checks (ПравоДоступа), and UI visibility are NOT '
         'reflected.',
         _schema({'roles': {'type': 'array', 'items': _STR}, 'path': _STR,
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB, 'group': _GROUP,
                  'full': _BOOL, 'format': _FORMAT}, ('roles',)),
         McpServer.effective_rights),
    Tool('role_diff',
         'Diff of TWO role sets: which (target, right) pairs exist only in set A, '
         'only in set B, or in both. Useful for "what will be lost if I narrow the '
         'role?" or "what does this extension role add?". Each set is a list of '
         'role names; rights are unified within each set (sparse: absence means '
         'NOT SET). Pages the diff (only-A entries first, then only-B).',
         _schema({'roles_a': {'type': 'array', 'items': _STR},
                  'roles_b': {'type': 'array', 'items': _STR},
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB, 'group': _GROUP,
                  'full': _BOOL}, ('roles_a', 'roles_b')),
         McpServer.role_diff),
    Tool('role_impact',
         'Impact analysis: what objects, methods, and SKD queries lose a right '
         'when a role is narrowed or excluded. Pass either role (single role) or '
         'roles_before/roles_after (two sets). For each lost target shows which '
         'methods reference it, which SKD queries use it, and where programmatic '
         'access checks (ПравоДоступа) are found (heuristic). Layers: static '
         'rights, RLS, programmatic checks (heuristic), UI visibility (out of '
         'scope). Boundary: privileged mode not extracted, dynamic calls not '
         'analyzed.',
         _schema({'role': _STR, 'roles_before': {'type': 'array', 'items': _STR},
                  'roles_after': {'type': 'array', 'items': _STR}, 'path': _STR,
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB, 'group': _GROUP,
                  'full': _BOOL, 'format': _FORMAT}, ()),
         McpServer.role_impact),
    Tool('module_outline',
         'Table of contents of a 1C module: signatures, comments, #Если '
         "regions, WITHOUT method bodies. code_name: 'obj' (object module), "
         "'mgr' (manager module) etc. Cheap way to inspect a module. "
         "exclude=<substring> hides methods whose NAME contains it "
         "(e.g. exclude='_old' to skip legacy methods); the answer reports "
         'how many were hidden.',
         _schema({'path': _STR, 'code_name': _STR, 'exclude': _STR,
                  'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.module_outline),
    Tool('get_method',
         'Full source of one procedure/function: signature, directives '
         '(&НаСервере…), description comment and body. If the method is an '
         'event-subscription handler, the answer names the subscriptions that '
         'call it — the platform calls those, so no call site exists in code. '
         'Use after find_methods/module_outline. For automated comparisons '
         'set body_only=true: content[0].text is the exact stored BSL body '
         'from declaration through EndProcedure/EndFunction. Targets one '
         'database (active or db=<alias>); failures set isError.',
         _schema({'path': _STR, 'code_name': _STR, 'name': _STR,
                  'body_only': _BOOL, 'db': _DB, 'group': _GROUP},
                 ('path', 'code_name', 'name')),
         McpServer.get_method),
    Tool('find_method_context',
         'A WINDOW into a method body instead of the whole body: lines around '
         'each occurrence of match, with the module line numbers, plus stable '
         'insertion markers (the previous and the next statement). Cheaper '
         'than get_method on a big method and the right way to pick a place '
         'to insert code. before/after = how many lines to show (default 20). '
         'Occurrences are PAGED (limit, default 3): the answer ends with the '
         'total count and the offset of the next page, so every occurrence '
         'stays readable without refining match.',
         _schema({'path': _STR, 'code_name': _STR, 'name': _STR,
                  'match': _STR, 'before': _INT, 'after': _INT,
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB,
                  'group': _GROUP},
                 ('path', 'code_name', 'name')),
         McpServer.find_method_context),
    Tool('method_dependencies',
         'Static analysis of ONE method: its parameters, the common modules it '
         'calls (and whether those methods exist and are Экспорт), the '
         'metadata it touches (Справочники.Х, Документы.Х…), the tables and '
         'fields of the queries inside it (each query is validated), and what '
         'could not be resolved. When other knowledge bases are open, '
         'references missing from this base are looked up there too and the '
         'answer names the base each one was found in. Pass scope=[aliases] '
         'to pin the RESOLUTION AREA to an explicit combination (main '
         'configuration + extensions, e.g. one release): a dependency found '
         'ONLY outside the scope is reported as such and never counts as '
         'available, a hit in several scope bases is reported as ambiguous. '
         'Pass expect={alias: file_sha256 or prefix} (ids from '
         'configuration_info) to pin exact snapshots: a base whose stored '
         'fingerprint differs is refused (queried base) or excluded from the '
         'area (scope base). CALL GRAPH: callers=True adds the inbound graph '
         '(who calls this method) and depth=2..3 expands the traversal; every '
         'edge carries the module line, the enclosing conditions '
         '(#Если/block, static approximation) and HOW it was resolved — '
         'direct common-module call, plain same-module call, unconfirmed '
         'object call, string dispatch via Вычислить/Выполнить (kept '
         'UNCONFIRMED — an unknown dynamic target stays unknown), or a '
         'PLATFORM link (event subscription, extension interception — '
         'registration is not an execution fact). diff_db=<alias> marks every '
         'graph node with whether that method changed vs the other base. '
         'Use it before porting a customization to '
         'another configuration — it lists everything the code needs there.',
         _schema({'path': _STR, 'code_name': _STR, 'name': _STR,
                  'scope': {'type': 'array', 'items': _STR},
                  'expect': {'type': 'object'},
                  'callers': _BOOL, 'depth': _INT, 'diff_db': _STR,
                  'db': _DB, 'group': _GROUP},
                 ('path', 'code_name', 'name')),
         McpServer.method_dependencies),
    Tool('method_result_schema',
         'Best-effort shape of the value a method RETURNS: columns added with '
         'Колонки.Добавить, keys of Новая Структура, and the result columns of '
         'the queries in the body (aliases / field names). Use it when a stock '
         'function returns a temporary table and you need to know its columns '
         'without guessing. HEURISTIC: names built at runtime are reported as '
         'dynamic, and the answer says what it could not see.',
         _schema({'path': _STR, 'code_name': _STR, 'name': _STR, 'db': _DB, 'group': _GROUP},
                 ('path', 'code_name', 'name')),
         McpServer.method_result_schema),
    Tool('find_methods',
         'Search 1C methods. mask = substring of name/signature/description '
         "(e.g. 'ПриПроведении') — reuse existing code instead of inventing. "
         'text = substring inside method BODIES: the way to find EVERY place '
         'that touches something (all writes to a register, all calls of a '
         'common module, all uses of a field) without falling back to sql — '
         'each hit comes with its module line number and the line itself. '
         'mask and text may be combined; path narrows the search to one object '
         'and ALL its modules — the object itself plus its forms, commands and '
         'other subobjects. scope narrows WHERE in the body a text hit '
         "counts: 'all' (default), 'code' = executable code only (ignores "
         "comments AND string literals — e.g. skip task-tracker links in "
         "comments), 'strings' = string literals only, 'no_comments' = code + "
         'strings. Body search is case-insensitive and scans '
         'every method, so it takes seconds on a large base. text is a LITERAL '
         'fragment by default — FTS special characters and embedded quotes are '
         "matched as-is (e.g. text='\"Отбор.Услуга\"' finds that string literal); "
         'set fts_syntax=true to interpret text as a raw FTS5 query (AND/OR/NEAR, '
         'prefixes). Hits are paged: '
         'the answer ends with the total count and the offset of the next '
         'page, so page through a broad search instead of raising limit.',
         _schema({'mask': _STR, 'text': _STR, 'path': _STR, 'limit': _LIMIT,
                  'offset': _OFFSET,
                  'scope': {'type': 'string',
                            'enum': ['all', 'code', 'strings', 'no_comments']},
                  'fts_syntax': _BOOL,
                  'db': _DB, 'group': _GROUP}),
         McpServer.find_methods),
    Tool('form_bsl',
         'Показать макет управляемой формы как процедуру BSL. Путь самой формы '
         'из find_objects, например Справочник.Организации.ФормаЭлемента. '
         'Элементы, родители, пути к данным, реквизиты, команды и обработчики. '
         'По Form.xml или частично по elem.json из CF/CFE/EPF. По умолчанию без ID. '
         'full=true добавляет данные для сборки в bsl-trans-form. Нужен Form.xml '
         'из выгрузки или из confdb extract --full-forms. '
         'limit и offset в строках, по умолчанию 100, максимум 200. '
         'Для исходного кода обработчиков используйте module_outline и get_method.',
         _schema({'path': _STR, 'limit': _LIMIT, 'offset': _OFFSET, 'full': _BOOL,
                  'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.form_bsl),
    Tool('find_mxl',
         'Найти табличные макеты 1С по владельцу или пути макета path, точным именам '
         'parameter и area и фразе text. Параметр должен входить в указанную область.',
         _schema({'path': _STR, 'parameter': _STR, 'area': _STR, 'text': _STR,
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB, 'group': _GROUP}),
         McpServer.find_mxl),
    Tool('mxl_of',
         'Показать параметры и их области, границы областей или текст ячеек '
         '(до 500 символов на запись) по пути макета из find_mxl.',
         _schema({'path': _STR, 'section': {'type': 'string', 'enum': ['parameters', 'areas', 'text']},
                  'limit': _LIMIT, 'offset': _OFFSET, 'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.mxl_of),
    Tool('skd_search',
         'Найти схемы СКД в исходной выгрузке по тексту и признакам features через запятую '
         '(chart, table, period, conditionalAppearance). Без выгрузки доступны только запросы.',
         _schema({'text': _STR, 'features': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP}), McpServer.skd_search),
    Tool('skd_read',
         'Прочитать схему по path из skd_search. Разделы summary, parameters, fields, query, '
         'settings, variants, extras, totals, links, calculated, templates или BSL brief/custom/full. '
         'partial=true означает данные, выведенные только из запроса.',
         _schema({'path': _STR, 'section': _STR, 'name': _STR, 'dataset': _STR,
                  'variant': _STR, 'find': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP}, ('path',)), McpServer.skd_read),
    Tool('skd_of',
         'All SKD (report) queries of an object — the best examples of how '
         'THIS configuration queries its own tables.',
         _schema({'path': _STR, 'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.skd_of),
    Tool('find_skd',
         'Search across all SKD query texts (e.g. a table name like '
         "'РегистрНакопления.Запасы'). Returns snippets around the match.",
         _schema({'mask': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP}, ('mask',)),
         McpServer.find_skd),
    Tool('xdto_of',
         'Contents of an XDTO package: target namespace, imported namespaces, '
         'object types with their properties (type, obligatory, list, '
         'attribute/element form) and nested anonymous types. This is the '
         'contract of web/HTTP services and of message-based exchange. '
         'Optional type= shows a single type.',
         _schema({'path': _STR, 'type': _STR, 'db': _DB, 'group': _GROUP}, ('path',)),
         McpServer.xdto_of),
    Tool('find_xdto',
         'Search type and property NAMES inside every XDTO package of the base '
         '(e.g. the field of a message an exchange contract defines). Each hit '
         'names its package and type. Hits are one list — matching types '
         'first, then matching properties — paged by limit/offset; the answer '
         'names both counts.',
         _schema({'mask': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'db': _DB, 'group': _GROUP}, ('mask',)),
         McpServer.find_xdto),
    Tool('check_query',
         'Validate a 1C query: syntax (Russian keywords) + existence of '
         'tables/fields/reference chains against this configuration. ALWAYS '
         'run it on a query you wrote before using it. Status OK = fully '
         'verified; PARTIAL = syntax and known tables/fields are correct but '
         'some parameter-table fields could NOT be verified (their schema is '
         'unknown — the answer lists them); errors are listed explicitly. '
         'tables = schemas of external tables to verify TOO: '
         '{"ИмяТаблицы": {"Колонка": "Тип", ...}} (or a list of columns) — '
         'covers parameter tables (&Сотрудники, &Периоды) and temp tables '
         'created in another method; column types like СправочникСсылка.Х '
         'enable reference-chain checks. VALUE TABLE RULE: a value table '
         'passed as a query parameter (&ТЗ) may ONLY be used as the single '
         'source of a placing statement (ВЫБРАТЬ … ПОМЕСТИТЬ <ВТ> ИЗ &ТЗ); '
         'selecting from it directly or joining it is forbidden by the '
         'platform and reported as an error — join the temp table instead. '
         'With tables schema given, ВЫБРАТЬ * ПОМЕСТИТЬ inherits its columns.',
         _schema({'text': _STR,
                  'tables': {'type': 'object',
                             'description': 'External table schemas: '
                                            '{name: {column: type}} or '
                                            '{name: [columns]}'},
                  'db': _DB, 'group': _GROUP}, ('text',)),
         McpServer.check_query),
    Tool('check_syntax',
         'Check a 1C/BSL module with the built-in parser (no platform, no '
         'Java). THREE distinct sources — pick the right one: '
         '(1) text=<code> checks the code you pass (your current snippet or '
         'module); (2) file_path=<local .bsl/.txt> checks your CURRENT working '
         'file on disk — readable only from directories listed in '
         'syntax_check_dirs of ~/.confdb/config.json (the error tells how to '
         'add them); (3) path (+code_name, default "obj") checks the module '
         'SNAPSHOT stored in the knowledge base — the configuration AS '
         'EXTRACTED, NOT your working file (a freshly edited file is not in the '
         'base until re-extracted). text and file_path need NO knowledge base '
         'and work regardless of its schema revision; path reads the base. '
         'The answer starts with source identification: '
         'label, line count and SHA-256 of the exact text checked. By default '
         'checks SYNTAX only (grammar): '
         'diagnostics as line:col [Code] message (ParseError, '
         'InvalidCharacterInFile, preprocessor #Если/#Область balance, '
         'unclosed strings/brackets); empty = correct. Add semantic=True for '
         'SEMANTIC checks resolved against this configuration: calls to '
         'missing or non-export methods of common modules, argument counts '
         'for uniquely resolved local and common-module calls, references to '
         'nonexistent metadata objects (Справочники.Х and friends), queries '
         'embedded in the module (syntax + tables/fields vs the DB), '
         'client-code calls to server common modules, unused local variables, '
         'break/continue outside a loop, deprecated/insecure global calls '
         '(Вычислить/Выполнить, modal windows, file system, internet). '
         'Semantic notes come as a separate ERROR/WARNING/INFO section plus '
         'an explicit boundary report (what was checked, what stayed '
         'dynamic); names that resolve to nothing known (platform API, form '
         'attributes) are never flagged — that boundary is stated, not '
         'guessed.',
         _schema({'path': {'type': 'string',
                           'description': 'Object path in the knowledge base; '
                                          'checks the module snapshot AS '
                                          'EXTRACTED (not your working file). '
                                          'With code_name (default obj).'},
                  'code_name': _STR,
                  'text': {'type': 'string',
                           'description': 'BSL code to check directly (your '
                                          'current snippet/module); no '
                                          'knowledge base needed.'},
                  'file_path': {'type': 'string',
                                'description': 'Local .bsl/.txt file (your '
                                               'current working file). Readable '
                                               'only from directories listed in '
                                               'syntax_check_dirs of '
                                               '~/.confdb/config.json; the error '
                                               'explains how to add them. No '
                                               'knowledge base needed.'},
                  'semantic': _BOOL,
                  'db': _DB, 'group': _GROUP}),
         McpServer.check_syntax),
    Tool('syntax_search',
         'Fuzzy search in the PLATFORM SYNTAX HELPER — the built-in 1C '
         'documentation (a separate database, NOT a configuration base; '
         'attached with --syntax-db — db_list reports whether it is): '
         'global-context methods, types and their '
         'members, system-table fields. RU and EN names, word parts and '
         'typos all work (FTS5 + substring + Levenshtein). EXACT name matches '
         "rank first; a 'Type Method' query (e.g. 'ТабличныйДокумент "
         "Прочитать') resolves to that method of that type. Each hit: id, "
         'kind, name, and its parent (same member names in different types '
         'are told apart by it). Take the id to syntax_card.',
         _schema({'query': _STR, 'limit': _LIMIT}, ('query',)),
         McpServer.syntax_search),
    Tool('syntax_card',
         'Full documentation card of ONE syntax-helper topic by id: '
         'breadcrumb, kind, since-version, availability per platform '
         '(server / thick / thin / web client, mobile…), syntax, RU/EN '
         'signatures, return value, parameters with types, description, '
         'example, cross-links. This is platform-level knowledge — does a '
         'global method exist, what exactly it takes, where it may run — '
         'check it BEFORE writing code that uses a stdlib method. Ids marked '
         '(id=N) inside texts and links are syntax_card targets.',
         _schema({'id': _INT}, ('id',)),
         McpServer.syntax_card),
    Tool('syntax_children',
         'Navigate the syntax-helper tree: children of a topic (id omitted = '
         'the two roots «Объекты»/«Таблицы»). Kinds: type, method, property, '
         'ctor, event, field…; "+" marks topics that have descendants.',
         _schema({'id': _INT}),
         McpServer.syntax_children),
    Tool('sql',
         'Read-only SELECT escape hatch for anything not covered by the '
         'dedicated tools. Non-SELECT is rejected; LIMIT 200 enforced.',
         _schema({'query': _STR, 'db': _DB, 'group': _GROUP}, ('query',)),
         McpServer.sql),
    Tool('compare_object',
         'Compare ONE metadata object between two open knowledge bases in a '
         'single call: presence, attributes and their types, tabular sections, '
         'register dimensions/resources, forms and commands, modules, methods '
         '(signature, directives, body), SKD queries, and extracted form '
         'attributes, commands, parameters and event handlers. Use it for a standard vs '
         'a customized configuration, or for the same object in two releases. '
         'db_left/db_right are aliases from db_list (NOT the db parameter); '
         'path_right is needed only when the object is named differently in '
         'the right base. Differences are STRUCTURED items with stable ids '
         '(section:key), paged by limit/offset: the footer names the total, '
         'the shown range and the next offset, so the full list is always '
         'readable. format="json" returns the same items with completeness '
         'counters in the standard envelope. expect={alias: source SHA-256 or '
         'prefix} pins the source files during drill-down.',
         _schema({'path': _STR, 'db_left': _STR, 'db_right': _STR,
                  'path_right': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'format': _FORMAT, 'expect': {'type': 'object'}},
                 ('path', 'db_left', 'db_right')),
         McpServer.compare_object),
    Tool('method_diff',
         'Точное сравнение ОДНОГО МЕТОДА в двух базах: объявление (параметры и '
         'значения по умолчанию, Знач, Экспорт, директивы), исполняемый текст '
         '(unified diff с номерами строк модуля и контекстом обеих сторон), '
         'комментарии и форматирование — ОТДЕЛЬНЫЕ разделы. Комментарии и '
         'пробелы вне строковых литералов изменением не считаются; литералы и '
         'препроцессор сохраняются. Добавление только Экспорт не считается '
         'изменением исполняемого тела. Используйте после compare_object для '
         'детального анализа изменённого метода. Для переименованных или '
         'перемещённых методов задайте path_right, code_name_right или name_right. '
         'expect={алиас: SHA-256} закрепляет исходники.',
         _schema({'path': _STR, 'code_name': _STR, 'name': _STR,
                  'db_left': _STR, 'db_right': _STR, 'context': _INT,
                  'path_right': _STR, 'code_name_right': _STR, 'name_right': _STR,
                  'expect': {'type': 'object'}},
                 ('path', 'code_name', 'name', 'db_left', 'db_right')),
         McpServer.method_diff),
    Tool('config_diff',
         'Сравнение двух конфигураций. mode=summary (по умолчанию) показывает '
         'общие счётчики и разницу в числе модулей у объектов. mode=detailed '
         'выводит добавленные, удалённые и изменённые объекты, разделы с '
         'различиями и смену пути по уникальному UUID в одной конфигурации. '
         'Детали доступны через compare_object и method_diff. limit/offset '
         'листают отчёт. format=json возвращает обе базы, список и следующий '
         'offset. expect={алиас: SHA-256 или префикс} закрепляет исходники.',
         _schema({'db_left': _STR, 'db_right': _STR, 'limit': _LIMIT, 'offset': _OFFSET,
                  'mode': {'type': 'string', 'enum': ['summary', 'detailed']},
                  'format': _FORMAT, 'expect': {'type': 'object'}},
                 ('db_left', 'db_right')),
         McpServer.config_diff),
    Tool('extension_diff',
         'What an EXTENSION does relative to the main configuration, in one '
         'call: new objects (marked with the extension name prefix), borrowed '
         'objects, the attributes the extension adds, and external '
         'dependencies (references to objects living outside the extension). '
         'Extension methods come as an INTERCEPT MATRIX: method → directive '
         '(&Вместо replaces the target, &После/&Перед insert code around it, '
         '&ИзменениеИКонтроль changes it under control) → target method in '
         'the main configuration; own methods and missing targets are '
         'reported separately. Pass base_db_new (a second release of the '
         'main configuration) to see target availability per object/module/method, '
         'changes to signatures and borrowed objects, collisions with new '
         'base objects, and extension code locations calling changed targets. '
         'Use expect={alias: SHA-256 or prefix} to pin the input files.',
         _schema({'extension_db': _STR, 'base_db': _STR,
                  'base_db_new': _STR, 'limit': _LIMIT, 'expect': {'type': 'object'}},
                 ('extension_db', 'base_db')),
         McpServer.extension_diff),
    Tool('configuration_info',
         'Passport of the knowledge base itself: WHAT KIND of file it was built '
         'from (.cf configuration / .cfe extension / .epf external data '
         'processor / .erf external report), its name and synonym, its VERSION, '
         'compatibility mode (режим совместимости — external reports and data '
         'processors have none, an extension inherits it from the main '
         'configuration), extension name prefix, source file and the date the '
         'base was built, the SHA-256 of the source file (the same digest in '
         'two bases means they were built from the very same file, so no '
         're-extraction is needed), object/module/method counts. Call it first when you '
         'need to know WHICH configuration and which release you are looking '
         'at (e.g. before porting code between configurations).',
         _schema({'db': _DB, 'group': _GROUP}),
         McpServer.configuration_info),
    Tool('db_list',
         'List the knowledge bases open on this server: alias, file path, '
         'object/module/method counts, and one line per base with the kind of '
         'the source file (.cf/.cfe/.epf/.erf), its version and compatibility '
         'mode, plus the configuration group(s) each base belongs to; * marks '
         'the ACTIVE base that the other tools query by default. Several '
         'groups can be open at once — group_list shows the division. The '
         'last line reports the PLATFORM SYNTAX HELPER status: attached '
         '(platform version, topic count) or not (and how to attach it) — '
         'check it before the first syntax_* call.',
         _schema({}),
         McpServer.db_list),
    Tool('db_open',
         'Open one more knowledge base file while the server is running '
         '(e.g. an extension or a data processor extracted next to the main '
         'configuration) and make it active. path = path to the .db/.sqlite '
         'file given by the user; alias = optional short name (default: the '
         'file name without extension).',
         _schema({'path': _STR, 'alias': _STR}, ('path',)),
         McpServer.db_open),
    Tool('db_use',
         'Switch the ACTIVE knowledge base — the one all other tools query '
         'when the db parameter is omitted.',
         _schema({'alias': _STR}, ('alias',)),
         McpServer.db_use),
    Tool('db_close',
         'Close a knowledge base. alias omitted = the active one. The other '
         'open bases keep working.',
         _schema({'alias': _STR}),
         McpServer.db_close),
    # -- инструменты групп ---------------------------------------------------
    Tool('group_create',
         'Create a new configuration group. A group bundles related databases '
         '(main configuration + extensions + data processors) as a single unit. '
         'Use groups to compare different configurations or their versions.',
         _schema({'name': _STR}, ('name',)),
         McpServer.group_create),
    Tool('group_add_db',
         'Add an open database to a group. The database must be opened first '
         'via db_open. A database can belong to multiple groups.',
         _schema({'group': _STR, 'db': _STR}, ('group', 'db')),
         McpServer.group_add_db),
    Tool('group_remove_db',
         'Remove a database from a group. The database itself is NOT closed.',
         _schema({'group': _STR, 'db': _STR}, ('group', 'db')),
         McpServer.group_remove_db),
    Tool('group_list',
         'List all configuration groups with their databases — several groups '
         'can be open at the same time. * marks the ACTIVE group. Pass '
         'group=<name> to a data tool to query ONE group separately, or '
         "group='*' for every group at once; with no group parameter only the "
         'active BASE is queried, not the whole group.',
         _schema({}),
         McpServer.group_list),
    Tool('group_use',
         'Switch the ACTIVE configuration group: its first base becomes the '
         'active base, so tools called without group query that group. To '
         'query a group WITHOUT switching, pass group=<name> to the tool.',
         _schema({'group': _STR}, ('group',)),
         McpServer.group_use),
    Tool('group_close',
         'Delete a configuration group. Databases in the group are NOT closed.',
         _schema({'group': _STR}, ('group',)),
         McpServer.group_close),
]


def make_handler(server):
    """HTTP-обработчик MCP: Streamable HTTP (POST /mcp) и legacy SSE (/sse).

    state['lock'] охраняет ТОЛЬКО словарь сессий — его меняют поток SSE и
    POST /messages. Вызовы сервера сериализует McpServer.handle своей RLock:
    блокировка общая для stdio, HTTP и прямых вызовов из TUI, поэтому второй
    здесь не нужно (она лишь не пускала бы параллельные запросы в очередь
    раньше, чем их встретил сервер).
    """
    state = {'lock': threading.Lock(), 'sessions': {}}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = '1confdb-knw'

        def _send(self, code, body=None, extra=None):
            data = None if body is None else (
                json.dumps(body, ensure_ascii=False).encode('utf-8'))
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            for key, val in (extra or {}).items():
                self.send_header(key, val)
            self.send_header('Content-Length', str(len(data) if data else 0))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _read_msg(self):
            length = int(self.headers.get('Content-Length') or 0)
            try:
                return json.loads(self.rfile.read(length))
            except ValueError:
                return None

        def do_OPTIONS(self):
            self._send(204, extra={
                'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
                'Access-Control-Allow-Headers': 'Content-Type, Mcp-Session-Id'})

        def do_GET(self):
            path = urlparse(self.path)
            if path.path in ('/sse', '/mcp'):
                return self._sse_stream()
            return self._send(404, {'error': f'not found: {path.path}'})

        def do_DELETE(self):
            self._send(405, {'error': 'сессии не сохраняются'},
                       extra={'Allow': 'GET, POST'})

        def _sse_stream(self):
            # endpoint-событие нужно legacy SSE-клиентам; streamable-клиенты
            # (POST /mcp) по спецификации игнорируют неизвестные события
            sid = uuid.uuid4().hex
            events = queue.Queue()
            with state['lock']:
                state['sessions'][sid] = events
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(
                    f'event: endpoint\n'
                    f'data: /messages?session_id={sid}\n\n'.encode('utf-8'))
                self.wfile.flush()
                while True:
                    try:
                        msg = events.get(timeout=20)
                    except queue.Empty:
                        self.wfile.write(b': keep-alive\n\n')
                        self.wfile.flush()
                        continue
                    self.wfile.write((
                        f'event: message\n'
                        f'data: {json.dumps(msg, ensure_ascii=False)}\n\n'
                    ).encode('utf-8'))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            finally:
                with state['lock']:
                    state['sessions'].pop(sid, None)

        def do_POST(self):
            path = urlparse(self.path)
            if path.path not in ('/mcp', '/messages'):
                return self._send(404, {'error': f'not found: {path.path}'})
            msg = self._read_msg()
            if msg is None:
                return self._send(400, {'error': 'body must be a JSON-RPC message'})
            resp = server.handle(msg)
            if path.path == '/mcp':
                if resp is None:
                    return self._send(202)
                return self._send(200, resp)
            sid = parse_qs(path.query).get('session_id', [''])[0]
            with state['lock']:
                events = state['sessions'].get(sid)
            if events is None:
                return self._send(404, {'error': 'unknown session_id'})
            if resp is not None:
                events.put(resp)
            return self._send(202, {'status': 'accepted'})

    return Handler


def start_http_server(server, host='127.0.0.1', port=0):
    """Поднимает ThreadingHTTPServer; возвращает (httpd, фактический порт)."""
    httpd = ThreadingHTTPServer((host, port), make_handler(server))
    httpd.daemon_threads = True
    return httpd, httpd.server_address[1]


def _scan_roots():
    """Каталоги автопоиска базы: текущий и корень установки (при запуске из venv)."""
    roots = [os.getcwd()]
    if sys.prefix != getattr(sys, 'base_prefix', sys.prefix):
        # venv: два уровня вверх от python.exe — корень установки с bat-обёртками
        roots.append(os.path.dirname(os.path.dirname(
            os.path.dirname(sys.executable))))
    return list(dict.fromkeys(roots))


def find_db_candidates():
    """Базы .db/.sqlite в типовых местах: корень, db/, _out/ (без рекурсии)."""
    found = []
    for root in _scan_roots():
        for sub in ('', 'db', '_out'):
            directory = os.path.join(root, sub) if sub else root
            if not os.path.isdir(directory):
                continue
            for pattern in ('*.db', '*.sqlite'):
                for path in sorted(glob.glob(os.path.join(directory, pattern))):
                    path = os.path.abspath(path)
                    if os.path.isfile(path) and path not in found:
                        found.append(path)
    return found


def resolve_db(db):
    """Проверяет явный путь либо сам ищет базу; SystemExit(2), если не нашёл."""
    if db:
        if os.path.isfile(db):
            return db
        print(f'Файл базы не найден: {db}', file=sys.stderr)
        print('Укажите существующий путь к базе SQLite.', file=sys.stderr)
        raise SystemExit(2)
    return _find_single_db()


def resolve_dbs(dbs):
    """Список баз к открытию: проверяет явные пути; без путей — автопоиск одной."""
    if not dbs:
        return [_find_single_db()]
    resolved = []
    for path in dbs:
        if not os.path.isfile(path):
            print(f'Файл базы не найден: {path}', file=sys.stderr)
            print('Укажите существующий путь к базе SQLite.', file=sys.stderr)
            raise SystemExit(2)
        resolved.append(path)
    return resolved


def parse_group_spec(spec):
    """'ИМЯ=путь1;путь2' -> ('ИМЯ', ['путь1', 'путь2']).

    Разделитель имени — первый '=', поэтому путь может содержать '=' (в Windows
    это допустимый символ имени файла), а имя группы — нет. ';' разделяет пути
    внутри одного флага; повтор флага с тем же именем добавляет базы в ту же
    группу, так что ';' не обязателен.
    """
    text = str(spec)
    if '=' not in text:
        raise UserError(
            f'нужен вид ИМЯ=ПУТЬ (несколько путей — через ;): {spec}')
    name, _, rest = text.partition('=')
    name = name.strip()
    if not name:
        raise UserError(f'пустое имя группы: {spec}')
    paths = [p.strip().strip('"') for p in rest.split(';')]
    paths = [p for p in paths if p]
    if not paths:
        raise UserError(f'в группе «{name}» нет ни одного пути к базе')
    return name, paths


def collect_groups(specs):
    """[флаги --group] -> [(имя, [пути])]; порядок первого вхождения сохраняется."""
    ordered, index = [], {}
    for spec in specs or ():
        name, paths = parse_group_spec(spec)
        key = name.lower()
        if key not in index:
            index[key] = len(ordered)
            ordered.append((name, []))
        bucket = ordered[index[key]][1]
        for path in paths:
            if path not in bucket:
                bucket.append(path)
    return ordered


def resolve_groups(specs):
    """То же, что collect_groups, но с проверкой файлов (SystemExit 2)."""
    return [(name, resolve_dbs(paths)) for name, paths in collect_groups(specs)]


def _find_single_db():
    """last_db из конфига либо автопоиск единственной базы; SystemExit(2)."""
    last = load_config().get('last_db') or ''
    if last and os.path.isfile(last):
        print(f'База из ~/.confdb/config.json (last_db): {last}', file=sys.stderr)
        return last
    found = find_db_candidates()
    if len(found) == 1:
        print(f'База найдена автоматически: {found[0]}', file=sys.stderr)
        return found[0]
    if found:
        print('Найдено несколько баз — укажите путь явно:', file=sys.stderr)
        for path in found:
            print(f'  {path}', file=sys.stderr)
    else:
        print('База SQLite не найдена. Положите файл .db/.sqlite в текущий '
              'каталог (или в db/, _out/) либо укажите путь явно:',
              file=sys.stderr)
    print('Пример: 1confdb-knw база.sqlite', file=sys.stderr)
    raise SystemExit(2)


def _print_dbs(server):
    """Сообщает открытые базы, алиасы и группы (в stderr — не в поток протокола)."""
    for alias, info in server.dbs.items():
        mark = '*' if alias == server.active else ' '
        groups = server.groups_of(alias)
        tail = f' [в группах: {", ".join(groups)}]' if groups else ''
        print(f' {mark} база {alias}: {info["path"]}{tail}', file=sys.stderr)
    for name, aliases in server.groups.items():
        mark = '*' if name == server.active_group else ' '
        print(f' {mark} группа {name}: {", ".join(aliases) or "(пусто)"}',
              file=sys.stderr)
    if server.syntax:
        print(f'   синтакс-помощник: {server.syntax["path"]}', file=sys.stderr)


def resolve_syntax_db(explicit=None):
    """База синтакс-помощника: явный путь (--syntax-db) либо syntax_db из
    ~/.confdb/config.json. Возвращает путь или None (не подключать).

    Отсутствующий файл из конфига — предупреждение в stderr и None: сервер
    должен стартовать без помощника, а не падать из-за устаревшей записи;
    явный путь возвращается как есть (ошибка всплывёт при открытии).
    """
    if explicit:
        return explicit
    from .config import load_config
    value = load_config().get('syntax_db')
    if isinstance(value, str) and value.strip():
        path = value.strip()
        if os.path.isfile(path):
            return path
        print(f'syntax_db из ~/.confdb/config.json не найден — '
              f'синтакс-помощник не подключён: {path}', file=sys.stderr)
    return None


def _server_pidfile(db_path):
    """Путь pidfile сервера: `<база>.server.json` (читает dump.update)."""
    return os.path.abspath(db_path) + '.server.json'


def _write_pidfiles(server, port=None):
    """Pidfile на каждую открытую базу — метка «сервер жив» для confdb update.

    Обновление базы из выгрузки при живом сервере не требует остановки (WAL +
    hot reload по PRAGMA data_version), но полная пересборка файла не возмож­на,
    пока сервер держит его открытым — pidfile позволяет команде update/extract
    назвать причину и pid вместо загадочного PermissionError.
    """
    created = []
    for alias, info in server.dbs.items():
        path = _server_pidfile(info['path'])
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({'pid': os.getpid(), 'port': port, 'alias': alias,
                           'started': time.strftime('%Y-%m-%dT%H:%M:%S'),
                           'argv': ' '.join(sys.argv)}, f)
            created.append(path)
        except OSError:
            pass
    return created


def _remove_pidfiles(created):
    for path in created:
        try:
            os.remove(path)
        except OSError:
            pass


def serve_http(db_paths, host='127.0.0.1', port=8765, groups=None,
               syntax_db=None):
    if isinstance(db_paths, str):
        db_paths = [db_paths]
    group_items = _group_items(groups)
    for name, paths in group_items:
        for path in paths:
            if not os.path.isfile(path):
                print(f'Файл базы не найден: {path} (группа {name})',
                      file=sys.stderr)
                return 2
    for path in db_paths:
        if not os.path.isfile(path):
            print(f'Файл базы не найден: {path}', file=sys.stderr)
            return 2
    server = McpServer(db_paths, groups=group_items, syntax_db=syntax_db)
    # ответы на запросы LLM — в консоль (stderr), не в поток протокола
    server.llm_log_sink = lambda line: print(line, file=sys.stderr)
    # запись журнала в отдельную базу, если включена в конфиге (UI)
    llm_log.configure_server(server)
    _print_dbs(server)
    httpd, real_port = start_http_server(server, host, port)
    print(f'1confdb-knw: слушаю http://{host}:{real_port}/mcp '
          f'(legacy SSE: /sse); остановка — Ctrl+C.')
    if host == '127.0.0.1':
        print('С другой машины — через SSH-туннель: '
              f'ssh -L {real_port}:127.0.0.1:{real_port} user@host')
        print('Конфигурация клиента: '
              f'{{"mcpServers": {{"1confdb-knw": '
              f'{{"url": "http://127.0.0.1:{real_port}/mcp"}}}}}}')
    else:
        print('Внимание: порт открыт для внешних подключений без аутентификации; '
              'база отдаётся read-only.')
    try:
        import atexit
        pidfiles = _write_pidfiles(server, real_port)
        atexit.register(_remove_pidfiles, pidfiles)
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('Сервер остановлен.')
    finally:
        httpd.server_close()
        try:
            _remove_pidfiles(pidfiles)
        except NameError:
            pass
        # соединения закрываются явно: процесс может ещё жить (встроенный
        # запуск из TUI), а файлы баз должны стать свободными для пересборки
        server.close_all()
    return 0


def main(argv=None):
    # stdio-транспорт MCP обязан быть UTF-8; на Windows в пайпе stdout/stdin
    # по умолчанию cp1251 — клиенты (Claude Code и др.) получали кракозябры
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding='utf-8')
        except Exception:  # noqa: BLE001
            pass
    # Список баз и групп при старте печатается в stderr, и клиент читает его из
    # пайпа тем же UTF-8; в живой консоли (запуск из TUI) оставляем кодовую
    # страницу терминала, иначе русский текст станет нечитаемым.
    if not sys.stderr.isatty():
        try:
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(
        prog='1confdb-knw',
        description='MCP-сервер знаний по конфигурации 1С и BSL '
                    '(stdio по умолчанию; --port — HTTP для SSH-туннеля). '
                    'Можно открыть несколько баз сразу (основная конфигурация '
                    '+ расширения/обработки) — остальные через db_open на ходу. '
                    'Несколько групп конфигураций одновременно — повторяющимся '
                    '--group ИМЯ=ПУТЬ: группы остаются раздельными и '
                    'запрашиваются параметром group.')
    parser.add_argument(
        'db', nargs='*', default=None,
        help='пути к базам SQLite (можно несколько); без путей — last_db из '
             '~/.confdb/config.json или автопоиск *.db/*.sqlite '
             '(текущий каталог, db/, _out/)')
    parser.add_argument('--host', default='127.0.0.1',
                        help='адрес для HTTP-режима (по умолчанию 127.0.0.1)')
    parser.add_argument('--port', type=int, default=0,
                        help='порт HTTP-режима (без него — stdio)')
    parser.add_argument('--group', action='append', default=None,
                        metavar='ИМЯ=ПУТЬ',
                        help='группа конфигураций: имя и путь к базе. Повтор '
                             'флага добавляет базу в ту же группу, несколько '
                             'путей можно перечислить через ";". Групп может '
                             'быть несколько — все откроются одновременно '
                             '(активна первая), а инструменты будут запрашивать '
                             'их раздельно параметром group')
    parser.add_argument('--syntax-db', metavar='FILE', default=None,
                        help='база синтакс-помощника платформы (syntax.db, '
                             'собирается "confdb hbk build"): добавляет '
                             'инструменты syntax_search/syntax_card/'
                             'syntax_children — документацию встроенного '
                             'языка 1С. Без флага берётся путь из syntax_db '
                             'в ~/.confdb/config.json')
    args = parser.parse_args(argv)
    try:
        groups = resolve_groups(args.group)
    except ValueError as err:
        parser.error(str(err))
    syntax_db = resolve_syntax_db(args.syntax_db)
    if args.syntax_db and not os.path.isfile(args.syntax_db):
        parser.error(f'файл базы синтакс-помощника не найден: {args.syntax_db}')
    # Без --group пустой список баз означает автопоиск; с группами базы уже
    # названы в них, и искать что-то ещё не нужно
    dbs = resolve_dbs(args.db) if (args.db or not groups) else []
    if args.port:
        return serve_http(dbs, args.host, args.port, groups=groups,
                          syntax_db=syntax_db)
    server = McpServer(dbs, groups=groups, syntax_db=syntax_db)
    # ответы на запросы LLM — в консоль (stderr), не в поток протокола stdout
    server.llm_log_sink = lambda line: print(line, file=sys.stderr)
    # запись журнала в отдельную базу, если включена в конфиге (UI)
    llm_log.configure_server(server)
    _print_dbs(server)
    import atexit
    pidfiles = _write_pidfiles(server)
    atexit.register(_remove_pidfiles, pidfiles)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            resp = server.handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
                sys.stdout.flush()
    finally:
        _remove_pidfiles(pidfiles)
    return 0


if __name__ == '__main__':
    sys.exit(main())
