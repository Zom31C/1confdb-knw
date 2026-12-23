"""Чтение схем СКД из базы (skd_schema, ревизия 18) через skd-1c-builder.

Полный XML схемы (DataCompositionSchema) хранится в базе при извлечении,
поэтому папка выгрузки не нужна. Вызовы не записывают файлы и не исполняют BSL.
"""

import json
import re


def _builder():
    try:
        import skd_builder
    except ImportError as exc:
        raise ValueError('Установите skd-1c-builder версии 1.0 в окружение confdb') from exc
    return skd_builder


def _features_map():
    try:
        from skd_builder.library import FEATURES
    except ImportError as exc:
        raise ValueError('Установите skd-1c-builder версии 1.0 в окружение confdb') from exc
    return FEATURES


def search(conn, text='', features='', limit=20, offset=0):
    """Поиск схем по тексту и признакам над хранимым в базе XML (без выгрузки)."""
    feats = ([s.strip() for s in features.split(',') if s.strip()]
             if isinstance(features, str) else list(features or []))
    fmap = _features_map() if feats else {}
    if set(feats) - set(fmap):
        raise ValueError('Признаки: ' + ', '.join(sorted(fmap)))
    needle = (text or '').casefold()
    rows = conn.execute(
        'SELECT o.path, s.xml FROM skd_schema s JOIN meta_object o '
        'ON o.id=s.object_id ORDER BY o.path')
    found = []
    total = 0
    for path, xml in rows:
        if needle and needle not in path.casefold() and needle not in xml.casefold():
            continue
        flags = [k for k, marker in fmap.items() if marker in xml]
        if not set(feats) <= set(flags):
            continue
        if offset <= total < offset + limit:
            found.append({'path': path, 'features': flags})
        total += 1
    return {'total': total, 'offset': offset, 'items': found}


def read(conn, path, section='summary', name=None, dataset=None, variant=None, find=None,
         limit=25, offset=0):
    builder = _builder()
    # частичный режим: только текст запроса из skd_query (без полной схемы)
    if re.fullmatch(r'query:[0-9]{1,18}', path):
        row = conn.execute('SELECT query FROM skd_query WHERE id=?', (int(path[6:]),)).fetchone()
        if not row:
            raise ValueError('Не найден запрос СКД')
        if section not in ('summary', 'query', 'fields', 'parameters'):
            raise ValueError('По тексту запроса доступны только summary, query, fields, parameters')
        info = builder.query.analyze(row[0])
        if section == 'summary':
            result = {'query_chars': len(row[0]), 'fields': len(info['fields']),
                      'parameters': [p['name'] for p in info['parameters']]}
        elif section == 'query':
            lines = [{'line': i, 'text': line} for i, line in enumerate(row[0].splitlines(), 1)
                     if not find or find.casefold() in line.casefold()]
            result = {'total': len(lines), 'items': lines[offset:offset + limit]}
        else:
            values = [x for x in info[section] if not name or x['name'].casefold() == name.casefold()]
            result = {'total': len(values), 'items': values[offset:offset + limit]}
        return {'partial': True, 'source': 'skd_query', **result}
    # полная схема из базы (ревизия 18)
    row = conn.execute(
        'SELECT s.xml FROM skd_schema s JOIN meta_object o ON o.id=s.object_id '
        'WHERE o.path=?', (path,)).fetchone()
    if not row:
        raise ValueError('Схема не найдена: укажите path из skd_search')
    doc = builder.Schema(row[0].encode('utf-8'))
    if section in ('brief', 'custom', 'full'):
        lines = doc.export_bsl(section).splitlines()
        return {'total': len(lines), 'bsl': '\n'.join(lines[offset:offset + limit])}
    return doc.inspect(section, name=name, dataset=dataset, variant=variant, find=find,
                       limit=limit, offset=offset)


def result(data, limit, offset):
    end = offset + limit
    if end < data.get('total', 0):
        data = {**data, 'next_offset': end}
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))