"""Чтение схем через skd-1c-builder. Вызовы не записывают файлы и не исполняют BSL."""

import json
from pathlib import Path
import re


def _folder(conn):
    row = conn.execute('SELECT file FROM source LIMIT 1').fetchone()
    if row and row[0] and Path(row[0]).is_dir():
        root = Path(row[0]).resolve()
        if (root / 'ConfigDumpInfo.xml').is_file():
            return root
    return None


def _builder():
    try:
        import skd_builder
    except ImportError as exc:
        raise ValueError('Установите skd-1c-builder версии 1.0 в окружение confdb') from exc
    return skd_builder


def search(conn, text='', features='', limit=20, offset=0):
    root = _folder(conn)
    if root:
        return _builder().search(root, text, features, limit, offset)
    if features:
        raise ValueError('Поиск по настройкам требует доступной XML-выгрузки')
    rows = conn.execute(
        'SELECT q.id, o.path, q.query FROM skd_query q JOIN meta_object o '
        'ON q.object_id=o.id ORDER BY o.path, q.ord')
    found = []
    total = 0
    for rid, path, query in rows:
        if text.casefold() not in path.casefold() and text.casefold() not in query.casefold():
            continue
        if offset <= total < offset + limit:
            found.append({'path': f'query:{rid}', 'object': path, 'query_chars': len(query)})
        total += 1
    return {'partial': True, 'source': 'skd_query', 'total': total, 'items': found}


def read(conn, path, section='summary', name=None, dataset=None, variant=None, find=None,
         limit=25, offset=0):
    builder = _builder()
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
            result = {'total': len(lines), 'items': lines[offset:offset+limit]}
        else:
            values = [x for x in info[section] if not name or x['name'].casefold() == name.casefold()]
            result = {'total': len(values), 'items': values[offset:offset+limit]}
        return {'partial': True, 'source': 'skd_query', **result}
    root = _folder(conn)
    if not root or not re.fullmatch(r'(?:\w+/\w+/Templates|CommonTemplates)/\w+/Ext/Template\.xml', path):
        raise ValueError('Укажите path из skd_search для открытой выгрузки')
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not conn.execute(
            'SELECT 1 FROM dump_file WHERE path=?', (path,)).fetchone():
        raise ValueError('Путь отсутствует в выгрузке базы')
    doc = builder.Schema.load(file)
    if section in ('brief', 'custom', 'full'):
        lines = doc.export_bsl(section).splitlines()
        return {'total': len(lines), 'bsl': '\n'.join(lines[offset:offset+limit])}
    return doc.inspect(section, name=name, dataset=dataset, variant=variant, find=find,
                       limit=limit, offset=offset)


def result(data, limit, offset):
    end = offset + limit
    if end < data.get('total', 0):
        data = {**data, 'next_offset': end}
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))
