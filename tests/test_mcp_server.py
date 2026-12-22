"""Тесты MCP-сервера: протокол и инструменты на синтетической базе."""
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import confdb.mcp_server as mcp_server  # noqa: E402
from confdb.db.writer import SCHEMA_VERSION, write_db  # noqa: E402
from confdb.mcp_server import (McpServer, collect_groups,  # noqa: E402
                               parse_group_spec, resolve_db, resolve_groups,
                               start_http_server)

from test_writer import _write, make_chart_dump, make_dump  # noqa: E402
from test_writer_roles import RIGHT_READ, ROLE_RIGHTS, _role_dir  # noqa: E402
from test_compare import _add_method  # noqa: E402


def _server(tmp_path_factory):
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf')
    return McpServer(db)


def _call(server, tool, **args):
    resp = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': tool, 'arguments': args}})
    return resp['result']


def _typed_db(tmp_path, name, root_type):
    """Минимальная база confdb с заданным типом корневого объекта (для выбора
    активной базы в группе): meta_object + source.root_type, своя ревизия."""
    p = str(tmp_path / name)
    conn = sqlite3.connect(p)
    conn.execute('CREATE TABLE meta_object(id INTEGER PRIMARY KEY, path TEXT)')
    conn.execute('CREATE TABLE module(id INTEGER PRIMARY KEY, object_id INTEGER)')
    conn.execute('CREATE TABLE method(id INTEGER PRIMARY KEY, module_id INTEGER)')
    conn.execute('CREATE TABLE source(id INTEGER PRIMARY KEY, file TEXT,'
                 ' root_type TEXT, root_name TEXT)')
    ext = {'Configuration': '.cf', 'ConfigurationExtension': '.cfe',
           'ExternalDataProcessor': '.epf'}.get(root_type, '.cf')
    conn.execute('INSERT INTO source(file, root_type, root_name) VALUES (?,?,?)',
                 (name + ext, root_type, name))
    conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
    conn.commit()
    conn.close()
    return p


def _stamp(db, revision):
    """Перезаписывает ревизию схемы базы: writer штампует её при создании."""
    conn = sqlite3.connect(db)
    conn.execute(f'PRAGMA user_version={int(revision)}')
    conn.commit()
    conn.close()


def test_initialize_has_primer(tmp_path_factory):
    server = _server(tmp_path_factory)
    resp = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
    instructions = resp['result']['instructions']
    assert 'db_list' in instructions and 'db_schema' in instructions
    assert len(instructions) < 2200
    assert resp['result']['protocolVersion']


def test_tools_list(tmp_path_factory):
    server = _server(tmp_path_factory)
    resp = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    names = {t['name'] for t in resp['result']['tools']}
    assert names == {'find_objects', 'object_card', 'object_tree', 'find_field',
                     'refs_of', 'role_rights', 'object_rights',
                     'effective_rights', 'role_diff', 'role_impact',
                     'module_outline', 'get_method',
                     'find_method_context', 'method_dependencies',
                     'method_result_schema', 'find_methods',
                     'skd_search', 'skd_read',
                     'skd_of', 'find_skd', 'find_mxl', 'mxl_of', 'form_bsl', 'xdto_of', 'find_xdto',
                     'check_query', 'check_syntax', 'db_schema', 'sql',
                     'syntax_search', 'syntax_card', 'syntax_children',
                     'compare_object', 'method_diff', 'config_diff',
                     'extension_diff', 'configuration_info',
                     'db_list', 'db_open', 'db_use', 'db_close',
                     'group_create', 'group_add_db', 'group_remove_db',
                     'group_list', 'group_use', 'group_close'}
    # проверку синтаксиса теперь делает нативный парсер confdb.bsl_syntax
    # (инструмент check_syntax) — единая сборка, отдельный вариант
    # 1confdb-knw-lsp / Java-прокси bsl_* больше не нужны
    assert 'check_syntax' in names
    # старого имени Java-варианта (check_bsl) в единой сборке нет
    assert 'check_bsl' not in names
    # каждый инструмент указывает функцию-обработчик и схему
    for tool in resp['result']['tools']:
        assert tool['description'] and tool['inputSchema']['type'] == 'object'


def test_llm_log_records_request_and_response(tmp_path_factory):
    """Ответ на запрос LLM попадает в журнал (консоль лога)."""
    server = _server(tmp_path_factory)
    assert server.llm_log_lines() == []
    resp = _call(server, 'db_list')
    text = resp['content'][0]['text']
    lines = server.llm_log_lines()
    assert any(ln.startswith('LLM → db_list') for ln in lines)
    # текст ответа сервера присутствует в журнале
    assert any(text.splitlines()[0] in ln for ln in lines)


def test_llm_log_records_unknown_tool_error(tmp_path_factory):
    server = _server(tmp_path_factory)
    server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                   'params': {'name': 'no_such_tool', 'arguments': {}}})
    assert any(ln.startswith('LLM ✗ no_such_tool')
               for ln in server.llm_log_lines())


def test_llm_log_sink_echoes_lines(tmp_path_factory):
    server = _server(tmp_path_factory)
    captured = []
    server.llm_log_sink = captured.append
    _call(server, 'db_list')
    assert captured and captured[0].startswith('LLM → db_list')


def test_llm_log_truncates_large_response(tmp_path_factory):
    from confdb.mcp_server import LLM_RESP_CHARS
    server = _server(tmp_path_factory)
    server._log_llm_call('sql', {'query': 'SELECT'}, 'x' * (LLM_RESP_CHARS + 500))
    assert any('обрезано' in ln for ln in server.llm_log_lines())


def test_llm_log_db_records_full_response(tmp_path_factory, tmp_path):
    """Включённый журнал пишет вызов в отдельную базу: полный ответ,
    длительность, база; кольцевой буфер консоли при этом остаётся."""
    from confdb import llm_log
    server = _server(tmp_path_factory)
    logdb = str(tmp_path / 'llm.sqlite')
    assert server.llm_writer is None          # по умолчанию запись выключена
    server.configure_llm_log(True, logdb)
    resp = _call(server, 'db_list')
    text = resp['content'][0]['text']
    result = llm_log.list_calls(logdb)
    assert result['total'] == 1
    row = result['rows'][0]
    assert row['tool'] == 'db_list' and row['is_error'] is False
    assert row['duration_ms'] is not None and row['duration_ms'] >= 0
    assert row['db'] == server.active
    full = llm_log.get_call(logdb, row['id'])
    assert full['response'] == text           # без обрезки
    assert server.llm_log_lines()             # консольный журнал тоже пишется


def test_llm_log_db_records_errors(tmp_path_factory, tmp_path):
    from confdb import llm_log
    server = _server(tmp_path_factory)
    logdb = str(tmp_path / 'llm.sqlite')
    server.configure_llm_log(True, logdb)
    server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                   'params': {'name': 'no_such_tool', 'arguments': {}}})
    _call(server, 'sql', query='SELECT * FROM нет_такой')
    result = llm_log.list_calls(logdb, errors_only=True)
    assert result['total'] == 2
    assert {r['tool'] for r in result['rows']} == {'no_such_tool', 'sql'}


def test_llm_log_db_large_response_not_truncated(tmp_path_factory, tmp_path):
    from confdb import llm_log
    from confdb.mcp_server import LLM_RESP_CHARS
    server = _server(tmp_path_factory)
    logdb = str(tmp_path / 'llm.sqlite')
    server.configure_llm_log(True, logdb)
    body = 'полная строка ответа\n' * 3000
    assert len(body) > LLM_RESP_CHARS
    server._log_llm_call('sql', {'query': 'SELECT'}, body)
    row = llm_log.list_calls(logdb)['rows'][0]
    assert llm_log.get_call(logdb, row['id'])['response'] == body


def test_llm_log_db_toggle_off_and_close_all(tmp_path_factory, tmp_path):
    from confdb import llm_log
    server = _server(tmp_path_factory)
    logdb = str(tmp_path / 'llm.sqlite')
    server.configure_llm_log(True, logdb)
    _call(server, 'db_list')
    server.configure_llm_log(False)
    assert server.llm_writer is None
    _call(server, 'db_list')                  # выключено — новых записей нет
    assert llm_log.list_calls(logdb)['total'] == 1
    # повторное включение и close_all освобождают файл (Windows)
    server.configure_llm_log(True, logdb)
    server.close_all()
    assert server.llm_writer is None
    os.remove(logdb)


def test_close_all_releases_db_files(tmp_path_factory, tmp_path):
    """close_all освобождает файлы: Windows держит их, пока соединение живо.

    Сценарий пользователя: HTTP-сервер остановлен из панели TUI, но процесс
    жив — без закрытия соединений extract/update не могут пересобрать базу.
    """
    server = _server(tmp_path_factory)
    path = next(iter(server.dbs.values()))['path']
    # синтакс-помощник закрывается тем же вызовом
    syntax = tmp_path / 'syntax.db'
    conn = sqlite3.connect(str(syntax))
    conn.execute('CREATE TABLE topics(id INTEGER PRIMARY KEY, parent_id'
                 ' INTEGER, name_ru TEXT, name_en TEXT, kind TEXT)')
    conn.commit()
    conn.close()
    server.attach_syntax_db(str(syntax))

    server.close_all()
    assert server.dbs == {} and server.active is None
    assert server.groups == {} and server.syntax is None
    # с закрытыми соединениями файл базы удаляется (иначе WinError 32)
    os.remove(path)
    os.remove(str(syntax))


def test_find_objects_and_card(tmp_path_factory):
    server = _server(tmp_path_factory)
    text = _call(server, 'find_objects', mask='Справочник1')['content'][0]['text']
    assert 'Справочник.Справочник1' in text
    # вход в русском точечном формате
    card = _call(server, 'object_card', path='Справочник.Справочник1')['content'][0]['text']
    assert 'СсылкаАтрибут' in card and 'Товары' not in card
    # и в старом слэш-формате
    card_doc = _call(server, 'object_card',
                     path='Document/ЗаказПокупателя')['content'][0]['text']
    assert 'Документ.ЗаказПокупателя' in card_doc
    assert 'Табличная часть Товары' in card_doc and 'ТоварыНоменклатура' in card_doc


def test_tree_and_field(tmp_path_factory):
    server = _server(tmp_path_factory)
    tree = _call(server, 'object_tree', path='', depth=3)['content'][0]['text']
    assert 'Справочник.Справочник1' in tree
    assert 'Справочник.Справочник1.ФормаЭлемента' in tree
    fields = _call(server, 'find_field', name='Товары')['content'][0]['text']
    assert 'Документ.ЗаказПокупателя' in fields and '[табчасть Товары]' in fields


def test_methods(tmp_path_factory):
    server = _server(tmp_path_factory)
    found = _call(server, 'find_methods', mask='Тест')['content'][0]['text']
    assert 'процедура Тест()' in found
    method = _call(server, 'get_method', path='Catalog/Справочник1',
                   code_name='obj', name='Тест')['content'][0]['text']
    assert 'КонецПроцедуры' in method
    outline = _call(server, 'module_outline',
                    path='Catalog/Справочник1')['content'][0]['text']
    assert 'Процедура Тест()' in outline


def test_get_method_body_only(tmp_path_factory):
    server = _server(tmp_path_factory)
    args = dict(path='Catalog/Справочник1', code_name='obj', name='Тест')
    body = 'Процедура Тест()\r\n\tСообщить("тело:");  \r\n\r\nКонецПроцедуры'
    with sqlite3.connect(server.dbs[server.active]['path']) as conn:
        conn.execute("UPDATE method SET body=? WHERE name='Тест'", (body,))
    for db_args in ({}, {'db': server.active}):
        result = _call(server, 'get_method', **args, **db_args, body_only=True)
        assert result == {'content': [{'type': 'text', 'text': body}]}
    card = _call(server, 'get_method', **args)['content'][0]['text']
    assert card.startswith('=== база') and card.endswith('тело:\n' + body)
    for invalid in ({'db': '*'}, {'group': '*'}, {'name': 'НетМетода'},
                    {'path': 'Catalog/НетОбъекта'}):
        result = _call(server, 'get_method', **dict(args, **invalid), body_only=True)
        assert result.get('isError')
    server.close_all()


def test_check_and_sql(tmp_path_factory):
    server = _server(tmp_path_factory)
    ok = _call(server, 'check_query',
               text='ВЫБРАТЬ Т.СсылкаАтрибут ИЗ Справочник.Справочник1 КАК Т')
    text = ok['content'][0]['text']
    # Ответ содержит заголовок базы и 'OK'
    assert '=== база' in text and 'OK' in text
    bad = _call(server, 'check_query',
                text='ВЫБРАТЬ Т.Х ИЗ Справочник.Нет КАК Т')['content'][0]['text']
    assert 'неизвестная таблица' in bad
    res = _call(server, 'sql', query='SELECT COUNT(*) AS n FROM meta_object')
    assert 'n' in res['content'][0]['text']


def test_check_query_partial_status(tmp_path_factory):
    """Непроверенные поля параметров-таблиц → PARTIAL, а не OK (отзыв LLM)."""
    server = _server(tmp_path_factory)
    # таблица значений — только через ПОМЕСТИТЬ (правило платформы)
    text = ('ВЫБРАТЬ П.Ссылка ПОМЕСТИТЬ ВТ_П ИЗ &Таблица КАК П;'
            'ВЫБРАТЬ Т.Ссылка ИЗ Справочник.Справочник1 КАК Т, '
            'ВТ_П КАК П ГДЕ Т.Ссылка = П.Ссылка')
    resp = _call(server, 'check_query', text=text)['content'][0]['text']
    assert 'PARTIAL' in resp and 'П.Ссылка' in resp
    assert 'OK:' not in resp
    # полностью проверенный запрос — по-прежнему OK
    ok = _call(server, 'check_query',
               text='ВЫБРАТЬ Т.Ссылка ИЗ Справочник.Справочник1 КАК Т')
    assert 'OK:' in ok['content'][0]['text']


def test_check_syntax_text_ignores_schema_revision(tmp_path_factory, tmp_path):
    """Чистый синтаксис текста не зависит от ревизии базы (отзыв LLM 2026-11-13)."""
    dump = str(tmp_path_factory.mktemp('dump_old'))
    make_dump(dump)
    db = str(tmp_path / 'old.sqlite')
    write_db(dump, db, source_file='t.cf')
    _stamp(db, SCHEMA_VERSION - 3)
    server = McpServer(db)
    code = 'Процедура Тест()\nКонецПроцедуры'
    # инструмент данных по-прежнему отказывает
    resp = _call(server, 'find_objects', mask='Справочник')['content'][0]['text']
    assert 'устарела' in resp
    # чистый синтаксис переданного текста — работает
    resp = _call(server, 'check_syntax', text=code)['content'][0]['text']
    assert 'OK' in resp and 'устарела' not in resp
    # fan-out по всем базам — тоже без гейта
    resp = _call(server, 'check_syntax', text=code, db='*')['content'][0]['text']
    assert 'OK' in resp and 'устарела' not in resp
    # семантика базу читает — гейт остаётся
    resp = _call(server, 'check_syntax', text=code,
                 semantic=True)['content'][0]['text']
    assert 'устарела' in resp


def test_check_syntax_identifies_source(tmp_path_factory):
    """Шапка ответа: источник, число строк, SHA-256 проверенного текста."""
    import hashlib
    server = _server(tmp_path_factory)
    code = 'Процедура Тест()\nКонецПроцедуры\n'
    resp = _call(server, 'check_syntax', text=code)['content'][0]['text']
    assert 'Источник: переданный текст' in resp
    assert 'строк: 3' in resp
    assert hashlib.sha256(code.encode('utf-8')).hexdigest() in resp
    # модуль из базы — источник называется путём
    resp = _call(server, 'check_syntax',
                 path='Catalog/Справочник1')['content'][0]['text']
    assert 'Источник: Catalog/Справочник1 (obj)' in resp
    assert 'SHA-256:' in resp


def test_module_outline_exclude(tmp_path_factory):
    """exclude скрывает методы по маске имени (отзыв LLM: _old)."""
    server = _server(tmp_path_factory)
    full = _call(server, 'module_outline',
                 path='Catalog/Справочник1')['content'][0]['text']
    assert 'Процедура Тест()' in full
    filtered = _call(server, 'module_outline', path='Catalog/Справочник1',
                     exclude='Тест')['content'][0]['text']
    assert 'Процедура Тест()' not in filtered
    assert 'скрыто методов по фильтру' in filtered


def test_body_has_scope_regions():
    """Области поиска: комментарии //, строки "", даты '', перенос через |."""
    from confdb.mcp_server import body_has_scope, body_hits
    body = ('Процедура Тест()\n'
            '    // jira-123: ссылка на задачу\n'
            '    Сообщить("jira-456");\n'
            '    Х = jira789;\n'
            'КонецПроцедуры')
    assert body_has_scope(body, 'jira', 'all')
    assert body_has_scope(body, 'jira', 'code')        # jira789 в коде
    assert body_has_scope(body, 'jira', 'strings')     # jira-456 в строке
    assert body_has_scope(body, 'jira', 'no_comments')
    only_comment = 'Процедура Т()\n// jira-123\nКонецПроцедуры'
    assert body_has_scope(only_comment, 'jira', 'all')
    assert not body_has_scope(only_comment, 'jira', 'code')
    assert not body_has_scope(only_comment, 'jira', 'no_comments')
    assert not body_has_scope(only_comment, 'jira', 'strings')
    only_string = 'Процедура Т()\nСообщить("jira-123");\nКонецПроцедуры'
    assert body_has_scope(only_string, 'jira', 'strings')
    assert not body_has_scope(only_string, 'jira', 'code')
    # многострочная строка через | и дата в одинарных кавычках — литералы
    assert body_has_scope('Х = "начало jira\n|продолжение";', 'jira', 'strings')
    assert not body_has_scope('Х = "начало jira\n|продолжение";', 'jira', 'code')
    assert body_has_scope("Х = 'jira';", 'jira', 'strings')
    # экранированные кавычки "" не закрывают строку
    assert body_has_scope('Х = "а "" jira";', 'jira', 'strings')
    # body_hits с scope показывает только строки нужной области
    hits = body_hits(body, 'jira', scope='code')
    assert len(hits) == 1 and 'jira789' in hits[0]
    hits = body_hits(body, 'jira', scope='strings')
    assert len(hits) == 1 and 'jira-456' in hits[0]
    hits = body_hits(body, 'jira', scope='no_comments')
    assert len(hits) == 2


def test_find_methods_scope_filters_comments(tmp_path_factory, tmp_path):
    """scope=code/no_comments не находит иглу, живущую только в комментарии."""
    dump = str(tmp_path_factory.mktemp('dump_scope'))
    make_dump(dump)
    db = str(tmp_path / 'scope.sqlite')
    write_db(dump, db, source_file='t.cf', build_fts=False)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE method SET body='Процедура Тест()\n"
                 "// jira-123 ссылка\nКонецПроцедуры' WHERE name='Тест'")
    conn.commit()
    conn.close()
    server = McpServer(db)
    all_hits = _call(server, 'find_methods', text='jira')['content'][0]['text']
    assert 'Тест' in all_hits
    for scope in ('code', 'no_comments', 'strings'):
        resp = _call(server, 'find_methods', text='jira',
                     scope=scope)['content'][0]['text']
        assert 'ничего не найдено' in resp, scope
    # неверный scope — ошибка аргумента
    bad = _call(server, 'find_methods', text='jira', scope='wrong')
    assert bad.get('isError')


def test_object_card_sections_and_pagination(tmp_path_factory):
    """sections выбирает разделы; limit/offset листают поля табличных частей."""
    server = _server(tmp_path_factory)
    doc = 'Document/ЗаказПокупателя'
    full = _call(server, 'object_card', path=doc)['content'][0]['text']
    assert 'Реквизиты' in full and 'Табличная часть Товары' in full
    attrs = _call(server, 'object_card', path=doc,
                  sections='attrs')['content'][0]['text']
    assert 'Реквизиты' in attrs
    assert 'Табличная часть' not in attrs
    tabs = _call(server, 'object_card', path=doc,
                 sections='tabulars')['content'][0]['text']
    assert 'Табличная часть Товары' in tabs
    assert 'Реквизиты:' not in tabs
    # пагинация полей секции Оплата (3 поля): limit=2, offset=1
    page = _call(server, 'object_card', path=doc, sections='tabulars',
                 limit=2, offset=1)['content'][0]['text']
    assert 'всего найдено 3; показано 2–3' in page
    # неизвестный раздел — ошибка со списком доступных
    bad = _call(server, 'object_card', path=doc, sections='nope')
    assert bad.get('isError')
    assert 'неизвестные разделы' in bad['content'][0]['text']


def test_service_card_unbound_handlers():
    """Маршруты построчно; методы модуля без маршрута — отдельно."""
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE http_method(object_id, ord, url_template,'
                 ' http_method, handler)')
    conn.execute('CREATE TABLE method(id INTEGER PRIMARY KEY, name, module_id)')
    conn.execute('CREATE TABLE module(id INTEGER PRIMARY KEY, object_id)')
    conn.execute("INSERT INTO http_method VALUES (1, 0, '/x', 'GET', 'Получить')")
    conn.execute('INSERT INTO module VALUES (10, 1)')
    conn.execute("INSERT INTO method VALUES (1, 'Получить', 10),"
                 " (2, 'Служебный', 10)")
    text = '\n'.join(McpServer._service_card_lines(conn.execute, 1, 'HTTPService'))
    assert 'GET /x → обработчик Получить' in text
    assert 'Обработчики без маршрута (1): Служебный' in text
    conn.close()


def test_compact_responses_keep_access_to_details(tmp_path_factory):
    server = _server(tmp_path_factory)
    path = 'Catalog/Справочник1'
    db = server.dbs[server.active]['path']
    conn = sqlite3.connect(db)
    try:
        oid = conn.execute('SELECT id FROM meta_object WHERE path=?', (path,)).fetchone()[0]
        conn.executemany('INSERT INTO meta_attribute(object_id,ord,name,type_str) VALUES(?,?,?,?)',
                         [(oid, i + 100, f'Поле{i:02d}', 'Число') for i in range(25)])
        outline = '\n'.join(f'Процедура П{i:02d}()' for i in range(65))
        conn.execute('UPDATE module SET body=? WHERE object_id=?', (outline, oid))
        conn.commit()
    finally:
        conn.close()

    def result(tool, **args):
        response = _call(server, tool, **args)
        assert not response.get('isError'), response
        return response['content'][0]['text']

    card = result('object_card', path=path, sections='attrs')
    assert 'offset=20' in card and 'Поле24' not in card and db not in card
    assert 'Поле24' in result('object_card', path=path, sections='attrs', offset=20)
    assert 'Поле24' in result('object_card', path=path, sections='attrs', limit=0)
    tab = result('object_card', path='Document/ЗаказПокупателя', tabular='Оплата', limit=1)
    assert 'Табличная часть Оплата' in tab and 'Табличная часть Товары' not in tab
    head = result('module_outline', path=path)
    assert 'offset=60' in head and 'Процедура П60()' not in head
    assert 'Процедура П64()' in result('module_outline', path=path, offset=60)
    assert outline in result('module_outline', path=path, limit=0)
    assert 'meta_object' in result('db_schema')
    schema = result('db_schema', tables='module, method')
    assert 'module_id → module.id' in schema and 'object_id → meta_object.id' in schema
    assert 'form_command(' not in schema
    roles = json.loads(result('role_rights', role='НетРоли', format='json'))
    assert roles['db']['alias'] == server.active
    server.close_all()


def test_plain_syntax_without_an_open_db():
    response = _call(McpServer(), 'check_syntax', text='А = 1;')
    assert not response.get('isError')
    assert 'OK: синтаксических ошибок нет' in response['content'][0]['text']


def test_check_syntax_semantic_boundaries(tmp_path_factory):
    """Семантика печатает границы: что проверено, что осталось динамическим."""
    server = _server(tmp_path_factory)
    resp = _call(server, 'check_syntax', path='Catalog/Справочник1',
                 semantic=True)['content'][0]['text']
    assert 'Границы семантической проверки' in resp
    assert 'методов:' in resp
    assert 'динамических Вычислить/Выполнить' in resp
    assert 'платформенный API' in resp


def test_check_syntax_argument_coverage(tmp_path_factory):
    server = _server(tmp_path_factory)
    code = ('Процедура П()\n'
            '  НетПроцедуры();\n'
            '  ОбщийМодул1.Экспортная(1);\n'
            '  ОбщийМодуль1.Экспортная(1);\n'
            '  ОбщийМодуль1.Экспортная();\nКонецПроцедуры')
    out = _call(server, 'check_syntax', text=code, semantic=True)['content'][0]['text']
    assert '5:3 [ERROR] ArgumentCountMismatch' in out and 'Парам' in out
    assert 'проверено 2, пропущено 2' in out
    assert 'НетПроцедуры() (строка 2)' in out
    assert 'ОбщийМодул1.Экспортная() (строка 3)' in out
    assert 'существование локальной процедуры' in out and 'Опечатка' in out
    plain = _call(server, 'check_syntax', text=code)['content'][0]['text']
    assert 'ArgumentCountMismatch' not in plain
    server.close_all()


def test_check_syntax_file_path_allowlist(tmp_path_factory, tmp_path,
                                          monkeypatch):
    """file_path читает локальный .bsl только из разрешённых каталогов."""
    import hashlib
    server = _server(tmp_path_factory)
    allowed_dir = tmp_path / 'allowed'
    allowed_dir.mkdir()
    bsl = allowed_dir / 'module.bsl'
    code = 'Процедура Тест()\nКонецПроцедуры\n'
    bsl.write_text(code, encoding='utf-8')
    # не настроено — ошибка с подсказкой
    monkeypatch.setattr(mcp_server, 'load_config', lambda: {})
    bad = _call(server, 'check_syntax', file_path=str(bsl))
    assert bad.get('isError')
    assert 'syntax_check_dirs' in bad['content'][0]['text']
    # настроено — проверка работает, исходник идентифицирован
    monkeypatch.setattr(mcp_server, 'load_config',
                        lambda: {'syntax_check_dirs': [str(allowed_dir)]})
    resp = _call(server, 'check_syntax',
                 file_path=str(bsl))['content'][0]['text']
    assert 'OK' in resp and str(bsl) in resp
    # хэш — от фактического текста файла (write_text мог заменить \n на \r\n)
    assert hashlib.sha256(bsl.read_bytes()).hexdigest() in resp
    # файл вне разрешённого каталога — отказ
    other = tmp_path / 'other.bsl'
    other.write_text(code, encoding='utf-8')
    bad = _call(server, 'check_syntax', file_path=str(other))
    assert bad.get('isError') and 'не разрешён' in bad['content'][0]['text']
    # обход через .. не выводит за пределы разрешённого каталога
    escape = str(allowed_dir / '..' / 'other.bsl')
    bad = _call(server, 'check_syntax', file_path=escape)
    assert bad.get('isError') and 'не разрешён' in bad['content'][0]['text']
    # неразрешённое расширение — отказ
    exe = allowed_dir / 'module.exe'
    exe.write_text(code, encoding='utf-8')
    bad = _call(server, 'check_syntax', file_path=str(exe))
    assert bad.get('isError') and '.bsl' in bad['content'][0]['text']
    # cp1251 читается (выгрузки конфигуратора бывают в обеих кодировках)
    ansi = allowed_dir / 'ansi.bsl'
    ansi.write_bytes(code.encode('cp1251'))
    resp = _call(server, 'check_syntax',
                 file_path=str(ansi))['content'][0]['text']
    assert 'OK' in resp


def test_check_syntax_file_path_ignores_schema_revision(tmp_path_factory,
                                                        tmp_path, monkeypatch):
    """Чистый синтаксис локального файла не зависит от ревизии базы."""
    dump = str(tmp_path_factory.mktemp('dump_file_old'))
    make_dump(dump)
    db = str(tmp_path / 'old_file.sqlite')
    write_db(dump, db, source_file='t.cf')
    _stamp(db, SCHEMA_VERSION - 3)
    server = McpServer(db)
    bsl = tmp_path / 'm.bsl'
    bsl.write_text('Процедура Тест()\nКонецПроцедуры', encoding='utf-8')
    monkeypatch.setattr(mcp_server, 'load_config',
                        lambda: {'syntax_check_dirs': [str(tmp_path)]})
    resp = _call(server, 'check_syntax',
                 file_path=str(bsl))['content'][0]['text']
    assert 'OK' in resp and 'устарела' not in resp


def test_check_query_external_tables(tmp_path_factory):
    """tables задаёт схемы параметров-таблиц и ВТ: PARTIAL → OK, ошибки полей."""
    server = _server(tmp_path_factory)
    # таблица значений помещается во ВТ, соединение — уже с ВТ (правило 1С)
    q = ('ВЫБРАТЬ П.Ссылка КАК Ссылка ПОМЕСТИТЬ ВТ_П ИЗ &Таблица КАК П;'
         'ВЫБРАТЬ Т.Ссылка ИЗ Справочник.Справочник1 КАК Т, ВТ_П КАК П '
         'ГДЕ Т.Ссылка = П.Ссылка')
    # без схемы — PARTIAL с подсказкой про tables
    resp = _call(server, 'check_query', text=q)['content'][0]['text']
    assert 'PARTIAL' in resp and 'tables' in resp
    # со схемой — полная проверка
    resp = _call(server, 'check_query', text=q,
                 tables={'Таблица': {'Ссылка': 'СправочникСсылка.Справочник1'}})
    assert 'OK:' in resp['content'][0]['text']
    # неизвестная колонка внешней таблицы — ошибка
    resp = _call(server, 'check_query', text=q,
                 tables={'Таблица': {'Другое': None}})['content'][0]['text']
    assert 'неизвестное поле внешней таблицы' in resp
    # цепочка по типу колонки проверяется как у объекта
    q2 = ('ВЫБРАТЬ П.Ссылка.СсылкаАтрибут ПОМЕСТИТЬ ВТ_П '
          'ИЗ &Таблица КАК П')
    resp = _call(server, 'check_query', text=q2,
                 tables={'Таблица': {'Ссылка': 'СправочникСсылка.Справочник1'}})
    assert 'OK:' in resp['content'][0]['text']
    # список колонок без типов и JSON-строка тоже принимаются
    resp = _call(server, 'check_query', text=q,
                 tables={'Таблица': ['Ссылка']})['content'][0]['text']
    assert 'OK:' in resp
    resp = _call(server, 'check_query', text=q,
                 tables='{"Таблица": ["Ссылка"]}')['content'][0]['text']
    assert 'OK:' in resp
    # прямое соединение с параметром-таблицей запрещено платформой
    resp = _call(server, 'check_query',
                 text='ВЫБРАТЬ Т.Ссылка ИЗ Справочник.Справочник1 КАК Т, '
                      '&Таблица КАК П ГДЕ Т.Ссылка = П.Ссылка',
                 tables={'Таблица': ['Ссылка']})['content'][0]['text']
    assert 'таблица значений &Таблица' in resp
    # временная таблица, созданная в другом методе (односегментная)
    q3 = 'ВЫБРАТЬ В.Колонка ИЗ ВТ КАК В'
    resp = _call(server, 'check_query', text=q3,
                 tables={'ВТ': {'Колонка': None}})['content'][0]['text']
    assert 'OK:' in resp
    resp = _call(server, 'check_query', text=q3,
                 tables={'ВТ': {'Другая': None}})['content'][0]['text']
    assert 'неизвестное поле внешней таблицы' in resp
    # русский точечный путь в литерале sql конвертируется во внутренний формат
    res = _call(server, 'sql',
                query="SELECT path FROM meta_object WHERE path = 'Справочник.Справочник1'")
    assert 'Catalog/Справочник1' in res['content'][0]['text']
    denied = _call(server, 'sql', query='DELETE FROM meta_object')
    assert denied.get('isError')


def test_check_syntax_text_ok(tmp_path_factory):
    server = _server(tmp_path_factory)
    ok = _call(server, 'check_syntax', text=(
        'Процедура П(А, Знач Б = 1) Экспорт\n'
        '    Если А > Б Тогда\n'
        '        Сообщить("ок");\n'
        '    КонецЕсли;\n'
        'КонецПроцедуры\n'))['content'][0]['text']
    assert '=== база' in ok and 'OK' in ok and 'ошибок нет' in ok


def test_check_syntax_text_errors(tmp_path_factory):
    server = _server(tmp_path_factory)
    bad = _call(server, 'check_syntax', text=(
        'Процедура П()\n'
        '    А = "незакрытая\n'
        '    Если А Тогда\n'))['content'][0]['text']
    assert 'Синтаксические ошибки' in bad
    assert 'строковый литерал' in bad      # незакрытая строка
    assert 'КонецЕсли' in bad              # незакрытый Если (ошибка на EOF;
    # «КонецПроцедуры» там же на EOF гасится дедупликацией по позиции)
    # отдельно: незакрытая процедура сообщается, когда это единственная ошибка
    proc = _call(server, 'check_syntax', text=(
        'Процедура П()\n    А = 1;\n'))['content'][0]['text']
    assert 'КонецПроцедуры' in proc


def test_check_syntax_module_from_db(tmp_path_factory):
    """Режим path: модуль реконструируется из module.body + тел методов."""
    server = _server(tmp_path_factory)
    ok = _call(server, 'check_syntax',
               path='CommonModule/ОбщийМодуль1',
               code_name='obj')['content'][0]['text']
    assert 'OK' in ok and 'ошибок нет' in ok
    assert 'методов: 2' in ok              # Экспортная + Закрытая


def test_check_syntax_module_not_found(tmp_path_factory):
    server = _server(tmp_path_factory)
    out = _call(server, 'check_syntax',
                path='CommonModule/НетТакого', code_name='obj'
                )['content'][0]['text']
    assert 'модуль не найден' in out


def test_check_syntax_requires_path_or_text(tmp_path_factory):
    server = _server(tmp_path_factory)
    resp = _call(server, 'check_syntax')
    assert resp.get('isError')
    assert 'path' in resp['content'][0]['text']


def test_check_syntax_semantic_flag(tmp_path_factory):
    server = _server(tmp_path_factory)
    code = ('Процедура П()\n    Перем НеИспользуется;\n'
            '    ОбщийМодуль1.НетТакогоМетода();\nКонецПроцедуры\n')
    # без semantic — только синтаксис (он корректен), секции семантики нет
    plain = _call(server, 'check_syntax', text=code)['content'][0]['text']
    assert 'OK' in plain and 'Семантические' not in plain
    # с semantic — видны неиспользуемая переменная и отсутствующий метод
    sem = _call(server, 'check_syntax', text=code,
                semantic=True)['content'][0]['text']
    assert 'Семантические замечания' in sem
    assert 'UnusedLocalVariable' in sem
    assert 'MissingCommonModuleMethod' in sem


def test_check_syntax_semantic_clean(tmp_path_factory):
    server = _server(tmp_path_factory)
    sem = _call(server, 'check_syntax', semantic=True,
                text='Процедура П()\n    А = 1;\nКонецПроцедуры\n'
                )['content'][0]['text']
    assert 'Семантических замечаний нет' in sem


def test_check_syntax_semantic_tier2_metadata_and_query(tmp_path_factory):
    server = _server(tmp_path_factory)
    code = ('&НаКлиенте\n'
            'Процедура П()\n'
            '    А = Справочники.НетТакого.Создать();\n'
            '    Запрос.Текст = "ВЫБРАТЬ Т.Ссылка ИЗ Справочник.НетТакого КАК Т";\n'
            '    ОбщийМодуль1.Экспортная(1);\n'
            'КонецПроцедуры\n')
    sem = _call(server, 'check_syntax', text=code,
                semantic=True)['content'][0]['text']
    assert 'MetadataObjectMissing' in sem
    assert 'QueryToMissingMetadata' in sem
    # &НаКлиенте вызывает общий модуль с контекстом «Сервер»
    assert 'ClientServerCallConflict' in sem


def test_check_syntax_semantic_tier2_valid_not_flagged(tmp_path_factory):
    server = _server(tmp_path_factory)
    code = ('Процедура П()\n'
            '    А = Справочники.Справочник1.Создать();\n'
            '    Запрос.Текст = "ВЫБРАТЬ Т.СсылкаАтрибут ИЗ '
            'Справочник.Справочник1 КАК Т";\n'
            'КонецПроцедуры\n')
    sem = _call(server, 'check_syntax', text=code,
                semantic=True)['content'][0]['text']
    assert 'MetadataObjectMissing' not in sem
    assert 'QueryToMissingMetadata' not in sem
    assert 'ConfdbQueryValidation' not in sem


def test_refs_and_skd_empty(tmp_path_factory):
    server = _server(tmp_path_factory)
    refs = _call(server, 'refs_of', path='Catalog/Справочник1')['content'][0]['text']
    assert 'Ссылается на' in refs
    skd = _call(server, 'skd_of', path='Catalog/Справочник1')['content'][0]['text']
    assert 'нет запросов' in skd


# -- регистры, формы и паспорт конфигурации ---------------------------------

def test_object_card_register_groups(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='РегистрСведений.РегистрСведений1')['content'][0]['text']
    assert 'Периодичность: день' in card
    assert 'Режим записи: подчинение регистратору' in card
    # измерения/ресурсы/реквизиты — отдельными группами, а не плоским списком
    assert 'Измерения: Измерение1: Ссылка: Справочник.Справочник1' in card
    assert 'Ресурсы: Ресурс1: Число' in card
    assert 'Реквизиты: Реквизит1: Строка(10)' in card
    assert card.index('Измерения:') < card.index('Ресурсы:') < card.index('Реквизиты:')

    acc = _call(server, 'object_card',
                path='РегистрНакопления.РегистрНакопления1')['content'][0]['text']
    # у регистра накопления периодичности не бывает — и строки о ней нет
    assert 'Периодичность' not in acc
    assert 'Режим записи: подчинение регистратору' in acc
    assert 'Измерения: ИзмерениеНакопления' in acc
    assert 'Ресурсы: РесурсНакопления: Число' in acc


def test_object_card_children_and_plain_attributes(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Справочник.Справочник1')['content'][0]['text']
    assert 'Формы: ФормаЭлемента' in card
    # у справочника групп регистра нет: реквизиты одним списком, как раньше
    assert 'Измерения:' not in card
    assert card.count('Реквизиты:') == 1


def test_object_card_tabular_sections(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Документ.ЗаказПокупателя')['content'][0]['text']
    assert ('Табличная часть Товары: ТоварыНоменклатура: '
            'Ссылка: Справочник.Справочник1') in card
    # одноимённое поле другой ТЧ — своя запись, а не отброшенный дубликат
    assert 'Табличная часть Оплата: НомерЗаказа: Строка(11)' in card
    # у секции без извлечённых полей состав называется отсутствующим,
    # а не печатается полем с именем None; конфигурация не объявила в ней
    # ни одного поля — это факт, а не пробел извлечения
    assert 'Табличная часть Доставка: полей не объявлено' in card
    assert 'None' not in card


def test_object_card_predefined_accounts(tmp_path_factory):
    # предопределённые счета плана печатаются деревом, с видами субконто и их
    # флагами; корневой узел «Счета» в отчёт не попадает, но входит в дерево
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    make_chart_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf')
    server = McpServer(db)
    card = _call(server, 'object_card',
                 path='ПланСчетов.ПланСчетов1')['content'][0]['text']
    assert 'Предопределённые счета (3):' in card
    assert '\n  01 ОсновныеСредства — Основные средства\n' in card
    assert '\n    01.01 ОСвОрганизации — Основные средства в организации\n' in card
    assert ('      субконто: Основные средства [Суммовой;Валютный;Количественный]'
            in card)
    assert ('  41 Товары\n'
            '    субконто: Номенклатура [Суммовой;Валютный;Количественный];'
            ' Основные средства') in card

    # у справочника тот же блок называется «элементы» и идёт деревом
    card_cat = _call(server, 'object_card',
                     path='Справочник.Справочник1')['content'][0]['text']
    assert 'Предопределённые элементы (1):' in card_cat
    assert '  001 ПредЗначение — Предопределенное значение' in card_cat


def test_outdated_base_is_asked_to_rebuild(tmp_path_factory):
    """База чужой ревизии схемы не читается вовсе: ответ велит пересобрать её.

    writer штампует ревизию в PRAGMA user_version, сервер отвечает только на
    базы своей ревизии — вместо ошибки схемы на отсутствующей колонке посреди
    запроса (решение пользователя 2026-10-08).
    """
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 'old.sqlite')
    write_db(dump, db, source_file='old.cf')
    _stamp(db, SCHEMA_VERSION - 1)
    server = McpServer(db)

    for tool, args in (('role_rights', {'role': 'ТестоваяРоль'}),
                       ('object_rights', {'path': 'Справочник.Справочник1'}),
                       ('object_card', {'path': 'Справочник.Справочник1'}),
                       ('sql', {'query': 'SELECT COUNT(*) FROM role_rights_state'}),
                       ('configuration_info', {})):
        text = _text(server, tool, **args)
        assert 'база устарела' in text and '--force' in text, text
        assert 'no such' not in text and 'DB_SCHEMA' not in text, text

    # управление базами работает и вместо паспорта конфигурации называет ревизию
    raw = _call(server, 'get_method', path='Catalog/Справочник1', code_name='obj',
                name='Тест', body_only=True)
    assert raw.get('isError') and 'база устарела' in raw['content'][0]['text']
    listed = _text(server, 'db_list')
    assert f'схема {SCHEMA_VERSION - 1} — устарела' in listed
    assert f'сервер ждёт {SCHEMA_VERSION}' in listed
    assert 'configuration_info — подробно' not in listed
    assert 'база устарела' in listed
    server.close_db()


def test_object_card_sees_unextracted_tabular_fields(tmp_path_factory):
    # секция объявляет поля, но в базе их нет: паспорт называет это пробелом
    # извлечения и не выдаёт за пустую секцию конфигурации
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf')
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM meta_attribute WHERE tabular='Оплата'")
    conn.commit()
    conn.close()
    card = _call(McpServer(db), 'object_card',
                 path='Документ.ЗаказПокупателя')['content'][0]['text']
    assert 'Табличная часть Оплата: полей не извлечено' in card
    assert 'Табличная часть Доставка: полей не объявлено' in card


def test_object_card_header_names_type_in_russian(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Справочник.Справочник1')['content'][0]['text']
    # тип в паспорте — как в конфигураторе, без английского stem
    assert ('Справочник.Справочник1 — Справочник, имя Справочник1'
            in card.splitlines())
    assert '(Catalog)' not in card
    # в списке find_objects stem остаётся: это значение фильтра type= и
    # колонки meta_object.type для sql
    listed = _call(server, 'find_objects',
                   mask='Справочник1')['content'][0]['text']
    assert 'Справочник.Справочник1 — Справочник (Catalog)' in listed


def test_object_card_event_subscription(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Подписка на событие.ПодпискаТест')['content'][0]['text']
    # имя события — как в конфигураторе, без внутреннего английского имени
    assert 'Событие: ПередЗаписью' in card
    assert 'BeforeWrite' not in card
    assert 'Обработчик: Общий модуль.ОбщийМодуль1.Экспортная' in card
    # один источник распознан, второго в базе нет — и это сказано, а не потеряно
    assert ('Источники (2): Определяемый тип.ТипТест; '
            '1 из 2 не распознано') in card


def test_object_card_shows_subscriptions_of_a_source(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Определяемый тип.ТипТест')['content'][0]['text']
    assert ('Подписки на события: ПередЗаписью → '
            'Общий модуль.ОбщийМодуль1.Экспортная') in card
    # у объекта, на который ничего не подписано, такой строки нет
    other = _call(server, 'object_card',
                  path='Документ.ЗаказПокупателя')['content'][0]['text']
    assert 'Подписки на события' not in other


def test_get_method_names_event_subscriptions(tmp_path_factory):
    server = _server(tmp_path_factory)
    text = _call(server, 'get_method', path='Общий модуль.ОбщийМодуль1',
                 code_name='obj', name='Экспортная')['content'][0]['text']
    # обработчик подписки вызывает платформа: вызова в коде нет, поэтому
    # без этой строки метод выглядит неиспользуемым
    assert ('вызывается подписками на события: ПередЗаписью — '
            'Подписка на событие.ПодпискаТест (источников: 2)') in text
    other = _call(server, 'get_method', path='Общий модуль.ОбщийМодуль1',
                  code_name='obj', name='Закрытая')['content'][0]['text']
    assert 'вызывается подписками на события' not in other


def test_object_card_exchange_plan_content(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='План обмена.ПланОбмена1')['content'][0]['text']
    # состав плана — объекты, которые он синхронизирует; uuid в info обычные
    # meta_object.uuid, поэтому имена определяются, а не угадываются
    assert ('Состав плана обмена (2): Справочник.Справочник1, '
            'Определяемый тип.ТипТест') in card
    # у объекта, который не план обмена, такой строки нет
    other = _call(server, 'object_card',
                  path='Справочник.Справочник1')['content'][0]['text']
    assert 'Состав плана обмена' not in other


def test_object_card_names_why_a_type_is_unresolved(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Справочник.Справочник1')['content'][0]['text']
    # обобщённый тип платформы: цели у него нет, это не пробел извлечения
    assert 'Ссылка (тип не конкретизирован)' in card
    assert 'цель не определена' not in card
    # цель известна по имени из таблицы .10, но объекта в этой базе нет
    assert ('ОсиротевшаяСсылка: Ссылка: УдаленныйСправочник '
            '(объект не найден в базе)') in card


def test_object_card_xdto_namespace(tmp_path_factory):
    server = _server(tmp_path_factory)
    card = _call(server, 'object_card',
                 path='Пакет XDTO.ПакетТест')['content'][0]['text']
    assert 'Пространство имён: http://v8.1c.ru/test/package/1.0' in card
    # состав пакета в паспорте — счётчиком: типов бывает сотни
    assert 'Типов XDTO: 3, свойств: 5 (см. xdto_of)' in card


def test_xdto_of(tmp_path_factory):
    server = _server(tmp_path_factory)
    text = _call(server, 'xdto_of',
                 path='Пакет XDTO.ПакетТест')['content'][0]['text']
    assert 'Импортирует пространства имён: http://v8.1c.ru/test/base/1.0' in text
    assert ('Тип Товар (objectType), базовый d2p1:БазовыйТовар '
            '[http://v8.1c.ru/test/base/1.0]') in text
    assert '  Наименование: xs:string, обязательное, атрибут' in text
    # свойство-список с анонимным вложенным типом: его состав — большим отступом
    assert '  Позиции: вложенный тип, список' in text
    assert '    Тип (без имени) (typeDef)' in text
    assert '      Номер: xs:integer, элемент' in text
    # простой тип: ограничения и допустимые значения перечисления
    assert ('Тип ВидОперации (valueType), базовый xs:string '
            '[http://www.w3.org/2001/XMLSchema]') in text
    assert '  ограничения: maxLength=20' in text
    assert '  значения: Приход | Расход' in text
    # свойство, объявленное в пакете вне типов
    assert 'Свойства пакета (вне типов):' in text
    assert '    КорневойЭлемент: xs:string [localName=root]' in text

    one = _call(server, 'xdto_of', path='Пакет XDTO.ПакетТест',
                type='Товар')['content'][0]['text']
    assert 'Тип Товар (objectType)' in one
    assert 'Количество' in one
    missing = _call(server, 'xdto_of', path='Пакет XDTO.ПакетТест',
                    type='НетТакого')['content'][0]['text']
    assert 'тип не найден в пакете: НетТакого' in missing


def test_find_xdto(tmp_path_factory):
    server = _server(tmp_path_factory)
    hits = _call(server, 'find_xdto', mask='Количеств')['content'][0]['text']
    assert 'Пакет XDTO.ПакетТест — Товар.Количество: xs:decimal' in hits
    by_type = _call(server, 'find_xdto', mask='Товар')['content'][0]['text']
    assert 'Пакет XDTO.ПакетТест — тип Товар (базовый d2p1:БазовыйТовар)' in by_type
    assert 'в пакетах XDTO ничего не найдено по «НетТакогоСвойства»' in \
        _call(server, 'find_xdto', mask='НетТакогоСвойства')['content'][0]['text']


def test_characteristic_type_stem_is_translated():
    # класс декодера — ChartOfCharacteristicType, в единственном числе: при
    # множественном ключе в TYPE_RU тип печатался по-английски (и type_ru в
    # базе оказывался равен stem), а русское имя не находило объект
    assert mcp_server.ru_path('ChartOfCharacteristicType/Свойства') \
        == 'План видов характеристик.Свойства'
    assert 'ChartOfCharacteristicType' in \
        mcp_server._RU2TYPES_LOW['планвидовхарактеристик']


def test_path_type_is_case_insensitive(tmp_path_factory):
    server = _server(tmp_path_factory)
    # форма языка запросов и форма конфигуратора ведут к одному объекту
    query_form = _call(server, 'object_card',
                       path='РегистрНакопления.РегистрНакопления1')
    card_form = _call(server, 'object_card',
                      path='Регистр накопления.РегистрНакопления1')
    assert query_form['content'][0]['text'] == card_form['content'][0]['text']
    assert 'Измерения:' in query_form['content'][0]['text']


def test_configuration_info(tmp_path_factory):
    server = _server(tmp_path_factory)
    info = _call(server, 'configuration_info')['content'][0]['text']
    assert 'Конфигурация: ТестКонф (Тестовая конфигурация)' in info
    assert 'Версия конфигурации: 1.2.3.4' in info
    assert 'Режим совместимости: 8.3.21' in info
    assert 'Версия платформы: в файле конфигурации не хранится' in info
    assert 'Источник выгрузки: t.cf' in info
    assert 'запросов СКД' in info
    # db_list кратко повторяет тип файла, версию и режим совместимости
    lst = _call(server, 'db_list')['content'][0]['text']
    assert '1.2.3.4' in lst and '8.3.21' in lst
    assert 'Конфигурация (.cf)' in lst


# заголовок корня внешней обработки: ни версии, ни режима совместимости
PROC_HEADER = json.dumps({'name': '"ТестОбработка"', 'obj_version': '803'},
                         ensure_ascii=False)


def _server_as(tmp_path_factory, root_type, root_type_ru, source_file,
               header_json=None):
    """Сервер над базой, чей корень переписан под другой тип файла."""
    dump = str(tmp_path_factory.mktemp('dump-kind'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db-kind') / 'k.sqlite')
    write_db(dump, db, source_file=source_file)
    conn = sqlite3.connect(db)
    try:
        conn.execute('UPDATE meta_object SET type=?, type_ru=? '
                     'WHERE parent_id IS NULL', (root_type, root_type_ru))
        conn.execute('UPDATE source SET file=?', (source_file,))
        if header_json is not None:
            conn.execute('UPDATE meta_object SET header_json=? '
                         'WHERE parent_id IS NULL', (header_json,))
        conn.commit()
    finally:
        conn.close()
    return McpServer(db)


def test_configuration_info_extension(tmp_path_factory):
    server = _server_as(tmp_path_factory, 'ConfigurationExtension',
                        'Расширение конфигурации', 'Расширение1.cfe')
    info = _call(server, 'configuration_info')['content'][0]['text']
    assert 'Расширение конфигурации: ТестКонф' in info
    assert 'Версия расширения: 1.2.3.4' in info
    # режим совместимости расширение наследует, значение файла — справочное
    assert ('Режим совместимости: наследуется от основной конфигурации; '
            'в файле расширения указан 8.3.21') in info
    lst = _call(server, 'db_list')['content'][0]['text']
    assert 'Расширение конфигурации (.cfe)' in lst
    assert 'режим совместимости 8.3.21 (наследуется)' in lst


def test_configuration_info_external_report(tmp_path_factory):
    # .erf декодирует класс ExternalDataProcessor: тип файла виден только
    # по расширению исходника
    server = _server_as(tmp_path_factory, 'ExternalDataProcessor',
                        'Внешняя обработка', 'D:\\Отчёты\\МойОтчёт.erf',
                        header_json=PROC_HEADER)
    info = _call(server, 'configuration_info')['content'][0]['text']
    assert 'Внешний отчёт: ТестОбработка' in info
    assert 'Тип корня: Внешняя обработка (ExternalDataProcessor)' in info
    assert 'Версия отчёта: в файле не указана' in info
    assert 'Режим совместимости: не задаётся' in info
    lst = _call(server, 'db_list')['content'][0]['text']
    assert 'Внешний отчёт (.erf)' in lst
    assert 'режим совместимости' not in lst


# -- инструменты работы с кодом ---------------------------------------------

CM = 'CommonModule/ОбщийМодуль1'


def test_find_method_context(tmp_path_factory):
    server = _server(tmp_path_factory)
    out = _call(server, 'find_method_context', path=CM, code_name='obj',
                name='Экспортная', match='Выгрузить', before=1,
                after=1)['content'][0]['text']
    assert '>>' in out and 'Маркеры вставки' in out
    assert 'следующий оператор:  КонецФункции' in out
    # номера строк — модуля, а не тела метода
    assert 'строки модуля' in out
    miss = _call(server, 'find_method_context', path=CM, code_name='obj',
                 name='Экспортная', match='ЧегоНетВКоде')['content'][0]['text']
    assert 'не найдено' in miss and 'get_method' in miss
    nomatch = _call(server, 'find_method_context', path=CM, code_name='obj',
                    name='Закрытая')['content'][0]['text']
    assert 'match не задан' in nomatch


def test_find_method_context_pages_hits(tmp_path_factory):
    """Вхождений больше страницы: все дочитываются через offset (feedback п.1)."""
    server = _server(tmp_path_factory)
    db = list(server.dbs.values())[0]['path']
    conn = sqlite3.connect(db)
    body = '\n'.join([
        'Процедура Тест()',
        '    А = ТОЧКА1;',
        '    Б = 2;',
        '    В = ТОЧКА2;',
        '    Г = 3;',
        '    Д = ТОЧКА3;',
        '    Е = ТОЧКА4;',
        '    Ж = ТОЧКА5;',
        'КонецПроцедуры',
    ])
    conn.execute("UPDATE method SET body=? WHERE name='Тест'", (body,))
    conn.commit()
    conn.close()
    out = _call(server, 'find_method_context', path='Catalog/Справочник1',
                code_name='obj', name='Тест', match='ТОЧКА',
                before=0, after=0)['content'][0]['text']
    assert out.count('--- вхождение') == 3  # страница по умолчанию
    assert 'всего найдено 5 вхождений; показано 1–3' in out
    assert 'есть ещё 2 — следующий вызов с offset=3' in out
    rest = _call(server, 'find_method_context', path='Catalog/Справочник1',
                 code_name='obj', name='Тест', match='ТОЧКА',
                 before=0, after=0, offset=3)['content'][0]['text']
    assert rest.count('--- вхождение') == 2
    assert 'показано 4–5' in rest and 'это все результаты' in rest


def test_method_dependencies(tmp_path_factory):
    server = _server(tmp_path_factory)
    out = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Экспортная')['content'][0]['text']
    assert 'Параметры: Парам' in out
    assert 'Справочник.Справочник1' in out      # таблица запроса из кода
    assert 'Справочник1.СсылкаАтрибут' in out   # поле запроса
    assert 'ошибок 0' in out


def test_method_dependencies_manager_calls(tmp_path_factory, tmp_path):
    server = _server(tmp_path_factory)
    body = ('Процедура Тест()\n'
            '    А = Документы.ТипВсеСсылки();\n'
            '    Б = документы.типвсессылки ();\n'
            '    В = Документы.ТипВсеСсылки;\n'
            '    Г = Документы.ТипВсеСсылк();\n'
            '    Д = Справочники.Справочник1.НайтиПоКоду("1");\n'
            '    Е = Метаданные.Документы.Содержит(А);\n'
            'КонецПроцедуры')
    with sqlite3.connect(next(iter(server.dbs.values()))['path']) as conn:
        conn.execute("UPDATE method SET body=? WHERE name='Тест'", (body,))
    args = dict(path='Catalog/Справочник1', code_name='obj', name='Тест')
    offline = _call(server, 'method_dependencies', **args)['content'][0]['text']
    assert 'Документы.ТипВсеСсылки() — не проверено' in offline

    syntax = tmp_path / 'syntax.db'
    with sqlite3.connect(syntax) as conn:
        conn.execute('CREATE TABLE topics(id INTEGER PRIMARY KEY, parent_id INTEGER,'
                     ' name_ru TEXT, name_en TEXT, kind TEXT)')
        conn.executemany('INSERT INTO topics VALUES (?, ?, ?, ?, ?)', [
            (1, None, 'ДокументыМенеджер', None, 'type'),
            (2, 1, 'ТипВсеСсылки', 'AllRefsType', 'method'),
            (3, None, 'СправочникиМенеджер', None, 'type'),
            (4, 3, 'ТипВсеСсылк', None, 'method'),
        ])
    server.attach_syntax_db(str(syntax))
    out = _call(server, 'method_dependencies', **args)['content'][0]['text']
    assert 'Документы.ТипВсеСсылки() — метод платформы, syntax_card(id=2)' in out
    assert out.count('syntax_card(') == 1
    assert 'Содержит' not in out
    assert 'Документы.ТипВсеСсылк() — метод не найден в справке этого менеджера' in out
    assert 'Документы.ТипВсеСсылки -> НЕ НАЙДЕНО' in out  # обращение без скобок
    assert 'Справочники.Справочник1 -> Справочник.Справочник1' in out
    server.close_all()


def test_method_result_schema(tmp_path_factory):
    server = _server(tmp_path_factory)
    table = _call(server, 'method_result_schema', path=CM, code_name='obj',
                  name='Закрытая')['content'][0]['text']
    assert 'Сотрудник' in table and 'Колонка' in table
    assert 'таблиц значений: 1' in table
    assert 'эвристика' in table
    query = _call(server, 'method_result_schema', path=CM, code_name='obj',
                  name='Экспортная')['content'][0]['text']
    assert 'Колонка запроса' in query and 'Ссылка' in query
    assert 'Выгрузить' in query
    empty = _call(server, 'method_result_schema', path='Catalog/Справочник1',
                  code_name='obj', name='Тест')['content'][0]['text']
    assert 'не найдено' in empty


def test_analyze_resolves_modules_and_context(tmp_path_factory):
    """Разрешение вызовов: общие модули, метаданные, контекст клиент/сервер.

    Синтаксис модуля не проверяется — это делает BSL Language Server в варианте
    1confdb-knw-lsp, поэтому здесь только ссылки на метаданные и общие модули.
    """
    from confdb.bsl_analyzer import analyze, caller_context
    server = _server(tmp_path_factory)
    code = ('Процедура П(Данные)\n'
            '    ОбщийМодуль1.Экспортная(Данные);\n'
            '    ОбщийМодуль1.Закрытая();\n'
            '    ОбщийМодуль1.НетТакого();\n'
            '    Справочники.Справочник1.НайтиПоКоду("1");\n'
            '    Справочники.НетТакого.Создать();\n'
            '    Таблица = Новый ТаблицаЗначений;\n'
            '    Таблица.Колонки.Добавить("Сотрудник");\n'
            'КонецПроцедуры\n')
    report = analyze(code, server.bsl_ctx(), params=[],
                     caller_context=caller_context('&НаКлиенте', None))
    states = {(mod, name): state for mod, name, _line, state
              in report['modules']}
    assert states[('ОбщийМодуль1', 'Экспортная')] == 'ok'
    assert 'не Экспорт' in states[('ОбщийМодуль1', 'Закрытая')]
    assert 'не найден' in states[('ОбщийМодуль1', 'НетТакого')]
    meta = {(mgr, name): path for mgr, name, _line, path in report['metadata']}
    assert meta[('Справочники', 'Справочник1')] == 'Catalog/Справочник1'
    assert meta[('Справочники', 'НетТакого')] is None
    # цепочка Таблица.Колонки.Добавить() и параметр Данные — не «не разрешено»
    assert report['unknown'] == []
    # общий модуль с контекстом «Сервер» вызывается из клиентского кода
    assert report['context_warnings']
    assert 'серверный общий модуль' in report['context_warnings'][0]


def test_analyze_detects_dynamic_calls(tmp_path_factory):
    """Вычислить/Выполнить со строковыми литералами — динамические вызовы.

    Анализатор должен найти строковые литералы, переданные в Вычислить() и
    Выполнить(), и попытаться разрешить их как имена методов/модулей/объектов.
    """
    from confdb.bsl_analyzer import analyze
    server = _server(tmp_path_factory)
    code = ('Процедура Тест()\n'
            '    Вычислить("ОбщийМодуль1.Экспортная");\n'
            '    Вычислить("ОбщийМодуль1.Закрытая");\n'
            '    Вычислить("ОбщийМодуль1.НетТакого");\n'
            '    Вычислить("Справочники.Справочник1");\n'
            '    Вычислить("Справочники.НетТакого");\n'
            '    Вычислить("Неизвестный.Метод");\n'
            '    Вычислить("ОбщийМодуль1");\n'
            '    Выполнить("1 + 1");\n'
            'КонецПроцедуры\n')
    report = analyze(code, server.bsl_ctx())
    dynamic = report['dynamic_calls']
    # Литерал "1 + 1" не похож на идентификатор — не попадает
    by_literal = {lit: (func, res) for _line, func, lit, res in dynamic}
    assert 'ОбщийМодуль1.Экспортная' in by_literal
    assert 'ok' in by_literal['ОбщийМодуль1.Экспортная'][1]
    assert 'ОбщийМодуль1.Закрытая' in by_literal
    assert 'не Экспорт' in by_literal['ОбщийМодуль1.Закрытая'][1]
    assert 'ОбщийМодуль1.НетТакого' in by_literal
    assert 'не найден' in by_literal['ОбщийМодуль1.НетТакого'][1]
    assert 'Справочники.Справочник1' in by_literal
    assert 'объект метаданных' in by_literal['Справочники.Справочник1'][1]
    assert 'Справочники.НетТакого' in by_literal
    assert 'не найден' in by_literal['Справочники.НетТакого'][1]
    assert 'Неизвестный.Метод' in by_literal
    assert 'не разрешено' in by_literal['Неизвестный.Метод'][1]
    assert 'ОбщийМодуль1' in by_literal
    assert 'общий модуль' in by_literal['ОбщийМодуль1'][1]
    assert '1 + 1' not in by_literal  # не идентификатор


def test_find_methods_searches_bodies(tmp_path_factory):
    """text ищет подстроку внутри тел методов — того, чего mask дать не может."""
    server = _server(tmp_path_factory)
    out = _call(server, 'find_methods',
                text='Справочник.Справочник1')['content'][0]['text']
    assert 'ОбщийМодуль1' in out          # запрос с этой таблицей — в его теле
    assert 'строка ' in out               # с номером строки модуля
    # по имени/сигнатуре/описанию такой подстроки нет: без text модель
    # уходила бы в полнотекстовый sql
    by_name = _call(server, 'find_methods',
                    mask='Справочник.Справочник1')['content'][0]['text']
    assert 'ничего не найдено' in by_name


def test_find_methods_body_search_ignores_case(tmp_path_factory):
    """LIKE в SQLite сворачивает регистр только для ASCII — кириллицу сворачиваем сами."""
    server = _server(tmp_path_factory)
    for needle in ('Справочник.Справочник1', 'справочник.справочник1'):
        out = _call(server, 'find_methods',
                    text=needle)['content'][0]['text']
        assert 'ОбщийМодуль1' in out, needle


def _server_no_fts(tmp_path_factory):
    """Сервер над базой, собранной без FTS-индекса (extract --no-fts)."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf', build_fts=False)
    return McpServer(db), db


def test_find_methods_without_fts_falls_back_to_body_has(tmp_path_factory):
    """Без индекса поиск по телам работает (медленно), а не молча возвращает ноль."""
    server, _db = _server_no_fts(tmp_path_factory)
    assert server.dbs[server.active]['fts'] is None
    out = _call(server, 'find_methods',
                text='Справочник.Справочник1')['content'][0]['text']
    assert 'ОбщийМодуль1' in out


def test_find_methods_same_result_after_late_fts_build(tmp_path_factory):
    """Индекс, собранный позже (confdb fts), даёт ту же выдачу, что body_has."""
    from confdb.db.writer import build_fts_index
    server, db = _server_no_fts(tmp_path_factory)
    plain = _call(server, 'find_methods',
                  text='Справочник.Справочник1')['content'][0]['text']
    server.close_db()

    build_fts_index(db, workers=2)
    server = McpServer(db)
    # индекс приставной: таблицы внутри базы нет, сервер держит список шардов
    assert server.dbs[server.active]['fts'] is None
    assert server.dbs[server.active]['fts_shards']
    indexed = _call(server, 'find_methods',
                    text='Справочник.Справочник1')['content'][0]['text']
    # порядок выдачи строгий (путь, модуль, строка метода), поэтому оба пути
    # поиска — body_has и FTS-индекс — обязаны дать тот же список строк
    assert indexed.splitlines() == plain.splitlines()
    server.close_db()


def test_incomplete_fts_shards_are_not_used(tmp_path_factory):
    """Неполный приставной индекс — поиск через body_has, а не частичная выдача."""
    import os

    from confdb.db.writer import build_fts_index, fts_dir, fts_shard_paths
    server, db = _server_no_fts(tmp_path_factory)
    server.close_db()
    build_fts_index(db, workers=2)

    # сборку прервали: манифест пишется последним
    os.remove(os.path.join(fts_dir(db), 'index.json'))
    server = McpServer(db)
    assert server.dbs[server.active]['fts_shards'] is None
    out = _call(server, 'find_methods',
                text='Справочник.Справочник1')['content'][0]['text']
    assert 'ОбщийМодуль1' in out
    server.close_db()

    # шард потеряли: число файлов не сходится с манифестом
    build_fts_index(db, workers=2)
    shards = fts_shard_paths(db)
    assert shards
    os.remove(shards[-1])
    server = McpServer(db)
    assert server.dbs[server.active]['fts_shards'] is None
    server.close_db()


def test_empty_fts_index_is_not_used(tmp_path_factory):
    """Пустой индекс (сборку прервали) — не повод молча вернуть ноль."""
    from confdb.db.writer import FTS_TABLE
    server, db = _server_no_fts(tmp_path_factory)
    server.close_db()
    conn = sqlite3.connect(db)
    conn.execute(f'CREATE VIRTUAL TABLE {FTS_TABLE} USING fts5(body, tokenize=trigram)')
    conn.commit()
    conn.close()

    server = McpServer(db)
    assert server.dbs[server.active]['fts'] is None
    out = _call(server, 'find_methods',
                text='Справочник.Справочник1')['content'][0]['text']
    assert 'ОбщийМодуль1' in out


def test_find_methods_path_is_a_real_filter(tmp_path_factory):
    """path ограничивает поиск объектом.

    AND связывается сильнее OR, поэтому без скобок вокруг OR-группы фильтр
    применялся только к последней ветке и поиск «в одном объекте» молча
    возвращал методы всей конфигурации.
    """
    server = _server(tmp_path_factory)
    out = _call(server, 'find_methods', mask='Экспортная',
                path='Catalog/Справочник1')['content'][0]['text']
    assert 'ничего не найдено' in out
    own = _call(server, 'find_methods', mask='Экспортная',
                path=CM)['content'][0]['text']
    assert 'Экспортная' in own


def test_find_methods_path_covers_forms_and_commands(tmp_path_factory):
    """path ищет по ВСЕМ модулям объекта: формы, команды и прочие подобъекты
    (пользователь 2026-12-15: точный o.path=? отсекал их модули)."""
    server = _server(tmp_path_factory)
    db = server.dbs[server.active]['path']
    with sqlite3.connect(db) as conn:
        _add_method(conn, 'Catalog/Справочник1/Form/ФормаЭлемента', 'mod',
                    'ПриОткрытииФормы', 'Сообщить("форма");', 1)
        conn.execute(
            "INSERT INTO meta_object (source_id, parent_id, ord, path, type,"
            " name, type_ru, header_json)"
            " VALUES (1, (SELECT id FROM meta_object"
            " WHERE path='Catalog/Справочник1'), 1,"
            " 'Catalog/Справочник1/Command/ТестКоманда', 'CatalogCommand',"
            " 'ТестКоманда', 'Команда справочника', '{}')")
        _add_method(conn, 'Catalog/Справочник1/Command/ТестКоманда', 'mod',
                    'ОбработкаКоманды', 'Сообщить("команда");', 1)
    out = _call(server, 'find_methods', mask='ПриОткрытииФормы',
                path='Справочник.Справочник1')['content'][0]['text']
    assert 'ПриОткрытииФормы' in out
    out = _call(server, 'find_methods', mask='ОбработкаКоманды',
                path='Catalog/Справочник1')['content'][0]['text']
    assert 'ОбработкаКоманды' in out
    # у другого объекта этих подобъектов нет — фильтр не протекает
    out = _call(server, 'find_methods', mask='ОбработкаКоманды',
                path='Document/ЗаказПокупателя')['content'][0]['text']
    assert 'ничего не найдено' in out
    server.close_db()


def test_object_card_standard_attributes_respect_code_length(tmp_path_factory):
    """Карточка показывает применимые стандартные реквизиты: у справочника с
    длиной кода 0 реквизита Код нет (пользователь 2026-12-15)."""
    from test_header_props import _cat_cf
    server = _server(tmp_path_factory)
    db = server.dbs[server.active]['path']
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE meta_object SET header_json=? "
                     "WHERE path='Catalog/Справочник1'", (_cat_cf(code='3'),))
    out = _call(server, 'object_card', path='Справочник.Справочник1',
                sections='attrs')['content'][0]['text']
    assert 'Стандартные реквизиты:' in out
    assert 'Код' in out.split('Стандартные реквизиты:')[1]
    # тот же справочник с длиной кода 0: Кода в списке нет, есть пояснение
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE meta_object SET header_json=? "
                     "WHERE path='Catalog/Справочник1'",
                     (_cat_cf(code='0', desc='100'),))
    out2 = _call(server, 'object_card', path='Справочник.Справочник1',
                 sections='attrs')['content'][0]['text']
    std_line = next(l for l in out2.splitlines()
                    if l.startswith('Стандартные реквизиты:'))
    assert 'Код' not in std_line.split('(')[0]   # в списке имён Кода нет
    assert 'без Код' in std_line and 'длина кода 0' in std_line
    server.close_db()


def test_sql_body_has_folds_case_itself(tmp_path_factory):
    """body_has видна модели через sql — сворачивать регистр она обязана сама.

    Иначе вызов с иглой в верхнем или смешанном регистре молча вернул бы ноль,
    и модель сделала бы вывод, что обращений к объекту в коде нет.
    Игла намеренно не путь метаданных: литералы вида 'Справочник.Х'
    инструмент sql переписывает в 'Catalog/Х' ещё до выполнения (_sql_rewrite).
    """
    server = _server(tmp_path_factory)
    needle = 'КонецПроцедуры'
    counts = []
    for variant in (needle, needle.lower(), needle.upper()):
        out = _call(server, 'sql',
                    query='SELECT COUNT(*) AS n FROM method '
                          "WHERE body_has(body, '%s')" % variant
                    )['content'][0]['text']
        counts.append(out.rstrip().split()[-1])
    assert counts[0] != '0', counts
    assert counts[0] == counts[1] == counts[2], counts


def _ext_with_foreign_calls(tmp_path_factory):
    """«Расширение»: нет ни общего модуля, ни справочника основной базы,
    но есть метод, который к ним обращается (обычный случай для EPF/расширения)."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    conn = sqlite3.connect(ext_db)
    for path in (CM, 'Catalog/Справочник1'):
        conn.execute('DELETE FROM meta_object WHERE path=?', (path,))
    oid = conn.execute('SELECT id FROM meta_object '
                       "WHERE path='DataProcessor/ДопОбработка'").fetchone()[0]
    conn.execute("INSERT INTO module (object_id, code_name, context, body) "
                 "VALUES (?, 'obj', '', '')", (oid,))
    mid = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
    body = ('Процедура Обработать()\n'
            '    ОбщийМодуль1.Экспортная();\n'
            '    Справочники.Справочник1.НайтиПоКоду("1");\n'
            '    Справочники.НетТакого.Создать();\n'
            '    Запрос.Текст = "ВЫБРАТЬ 1 ИЗ Справочник.Справочник1";\n'
            'КонецПроцедуры\n')
    conn.execute('INSERT INTO method (module_id, ord, kind, name, signature, '
                 'is_export, directives, description, line_start, body) '
                 "VALUES (?, 1, 'процедура', 'Обработать', '', 0, '', '', 1, ?)",
                 (mid, body))
    conn.commit()
    conn.close()
    return main_db, ext_db


def test_method_dependencies_resolves_in_other_open_base(tmp_path_factory):
    """Зависимости EPF/расширения ищутся и в открытой рядом основной базе."""
    main_db, ext_db = _ext_with_foreign_calls(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    out = _call(server, 'method_dependencies', db='расширение',
                path='DataProcessor/ДопОбработка', code_name='obj',
                name='Обработать')['content'][0]['text']
    # объект основной конфигурации найден в соседней базе, а не «не найден»
    assert 'есть в базе «основная»' in out
    assert 'Справочник.Справочник1' in out
    # общий модуль — тоже оттуда, с проверкой Экспорт
    assert 'Зависимости из другой открытой базы' in out
    assert 'общий модуль в базе «основная»: Экспортная — Экспорт' in out
    # чего нет нигде — честно сказано, что проверены и соседние базы
    assert 'НЕ НАЙДЕНО в этой базе и в открытых рядом' in out
    # запрос проверен по метаданным своей базы — подсказываем перепроверить
    assert 'по метаданным ЭТОЙ базы' in out
    assert 'check_query(text, db=' in out


def test_method_dependencies_single_base_has_no_foreign_sections(tmp_path_factory):
    """Когда база одна, никаких «соседних баз» в ответе не появляется."""
    server = _server(tmp_path_factory)
    out = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Экспортная')['content'][0]['text']
    assert 'Зависимости из другой открытой базы' not in out
    assert 'и в открытых рядом' not in out


def test_method_dependencies_scope_keeps_outside_base_out(tmp_path_factory):
    """Приёмка feedback п.4: зависимость не «восстанавливается» из старой
    базы, открытой рядом, если та вне явной области разрешения."""
    main_db, ext_db = _ext_with_foreign_calls(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    out = _call(server, 'method_dependencies', db='расширение',
                path='DataProcessor/ДопОбработка', code_name='obj',
                name='Обработать', scope=[])['content'][0]['text']
    assert 'Область разрешения зависимостей: эта база (других баз в области нет)' in out
    # прежнее разрешение «есть в соседней базе» больше не выдаётся
    assert 'в этой базе НЕТ — есть в базе' not in out
    assert 'Зависимости из другой открытой базы' not in out
    # находки ВНЕ области названы явно, а не просто «не найдено»
    assert 'НЕ НАЙДЕНО в области разрешения; есть только ВНЕ области ' \
           'в базе «основная»' in out
    assert 'в области разрешения НЕТ; есть только вне области' in out
    # явная область с той же базой — снова разрешает
    out2 = _call(server, 'method_dependencies', db='расширение',
                 path='DataProcessor/ДопОбработка', code_name='obj',
                 name='Обработать', scope=['основная'])['content'][0]['text']
    assert 'Область разрешения зависимостей: эта база + «основная»' in out2
    assert 'в этой базе НЕТ — есть в базе «основная»' in out2
    # неизвестная база в scope — ошибка запроса, а не тихий игнор
    bad = _call(server, 'method_dependencies', db='расширение',
                path='DataProcessor/ДопОбработка', code_name='obj',
                name='Обработать', scope=['неттакой'])
    assert bad.get('isError')
    assert 'в области разрешения нет базы «неттакой»' in bad['content'][0]['text']


def test_method_dependencies_expect_pins_snapshot(tmp_path_factory):
    """expect закрепляет снимки: несовпавший отпечаток исключает базу."""
    main_db, ext_db = _ext_with_foreign_calls(tmp_path_factory)
    conn = sqlite3.connect(main_db)
    conn.execute("UPDATE source SET file_sha256='abcd1234" + '0' * 56 + "'")
    conn.commit()
    conn.close()
    server = McpServer([main_db, ext_db])
    common = dict(path='DataProcessor/ДопОбработка', code_name='obj',
                  name='Обработать', db='расширение', scope=['основная'])
    # префикс совпал с хранящимся отпечатком — база области используется
    ok = _call(server, 'method_dependencies', expect={'основная': 'abcd1234'},
               **common)['content'][0]['text']
    assert 'в этой базе НЕТ — есть в базе «основная»' in ok
    assert 'ИСКЛЮЧЕНА из области' not in ok
    # не совпал — база исключена, зависимость не «восстанавливается»
    bad = _call(server, 'method_dependencies', expect={'основная': 'ffff9999'},
                **common)['content'][0]['text']
    assert 'база «основная» ИСКЛЮЧЕНА из области' in bad
    assert 'снимок не соответствует ожидаемому' in bad
    assert 'в этой базе НЕТ — есть в базе' not in bad
    # снимок запрошенной базы не совпал — ошибка, а не ответ про другой релиз
    err = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Экспортная', db='основная',
                expect={'основная': 'ffff9999'})
    assert err.get('isError')
    assert 'снимок не соответствует ожидаемому' in err['content'][0]['text']
    # expect для неоткрытой базы — ошибка запроса
    err2 = _call(server, 'method_dependencies', path=CM, code_name='obj',
                 name='Экспортная', db='основная',
                 expect={'неттакой': 'abcd'})
    assert err2.get('isError') and 'неоткрытой базы' in err2['content'][0]['text']


def test_method_dependencies_callers_graph(tmp_path_factory):
    """Feedback п.5: входящий граф — строки, условия, способ разрешения, глубина."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    conn = sqlite3.connect(main_db)
    _add_method(conn, CM, 'obj', 'Уровень2',
                'Процедура Уровень2()\n    #Если Сервер Тогда\n'
                '    ОбщийМодуль1.Экспортная();\n    #КонецЕсли\nКонецПроцедуры',
                30)
    _add_method(conn, CM, 'obj', 'Уровень3',
                'Процедура Уровень3()\n    Уровень2();\nКонецПроцедуры', 31)
    _add_method(conn, CM, 'obj', 'Динамический',
                'Процедура Динамический()\n    Вычислить("Экспортная");\n'
                'КонецПроцедуры', 32)
    conn.commit()
    conn.close()
    server = McpServer([main_db, ext_db])
    out = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Экспортная', callers=True, depth=2)['content'][0]['text']
    assert 'Вызывающие методы' in out
    # глубина 1: прямой вызов — строка модуля, условие препроцессора, разрешение
    assert 'глубина 1:' in out and 'Уровень2' in out
    assert 'прямой вызов общего модуля ОбщийМодуль1' in out
    assert '#Если Сервер' in out
    # глубина 2: вызывающий вызывающего — путь читается
    assert 'глубина 2:' in out and 'Уровень3' in out
    assert 'голый вызов: метод того же модуля или глобальный контекст' in out
    # строковая диспетчеризация остаётся неподтверждённой
    assert 'Динамический' in out
    assert 'диспетчеризация строкой, цель не подтверждена' in out


def test_method_dependencies_depth_path_to_write(tmp_path_factory):
    """Приёмка feedback п.5: путь к записи табличных частей прослеживается."""
    db = _make_db(tmp_path_factory, 'граф.sqlite')
    conn = sqlite3.connect(db)
    _add_method(conn, CM, 'obj', 'Входной',
                'Процедура Входной()\n    Средний();\nКонецПроцедуры', 40)
    _add_method(conn, CM, 'obj', 'Средний',
                'Процедура Средний()\n    ЗаписьВТЧ(Объект);\nКонецПроцедуры', 41)
    _add_method(conn, CM, 'obj', 'ЗаписьВТЧ',
                'Процедура ЗаписьВТЧ(Объект)\n'
                '    Строка = Объект.Товары.Добавить();\n'
                '    Строка.Номенклатура = '
                'Справочники.Справочник1.НайтиПоКоду("1");\n'
                'КонецПроцедуры', 42, sig='Объект')
    conn.commit()
    conn.close()
    server = McpServer([db])
    out = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Входной', depth=3)['content'][0]['text']
    assert 'Граф вызовов вниз' in out
    assert 'глубина 2:' in out and 'Средний' in out
    assert 'глубина 3:' in out and 'ЗаписьВТЧ' in out
    # конечная точка пути видна: целевой метод работает с метаданными
    assert 'в цели: метаданных 1' in out


def test_method_dependencies_diff_db_marks_nodes(tmp_path_factory):
    """Узлы графа связаны с различиями: отметка об изменении против другой базы."""
    left_db = _make_db(tmp_path_factory, 'левая.sqlite')
    right_db = _make_db(tmp_path_factory, 'правая.sqlite')
    conn = sqlite3.connect(left_db)
    _add_method(conn, CM, 'obj', 'Вызывающий',
                'Процедура Вызывающий()\n    ОбщийМодуль1.Экспортная();\n'
                'КонецПроцедуры', 30)
    conn.commit()
    conn.close()
    conn = sqlite3.connect(right_db)
    _add_method(conn, CM, 'obj', 'Вызывающий',
                'Процедура Вызывающий()\n    ОбщийМодуль1.Экспортная();\n'
                '    // комментарий\nКонецПроцедуры', 30)
    conn.commit()
    conn.close()
    server = McpServer([left_db, right_db])
    out = _call(server, 'method_dependencies', path=CM, code_name='obj',
                name='Экспортная', db='левая', callers=True,
                diff_db='правая')['content'][0]['text']
    assert 'к базе «правая»: изменилось: комментарии' in out


def test_error_categories(tmp_path_factory):
    server = _server(tmp_path_factory)
    denied = _call(server, 'sql', query='DELETE FROM meta_object')
    assert denied.get('isError')
    assert 'ошибка [BAD_REQUEST]' in denied['content'][0]['text']
    # неизвестный аргумент — BAD_ARGS, а не INTERNAL
    bad_args = _call(server, 'find_objects', mask='Х', несуществующийПараметр=1)
    assert bad_args.get('isError')
    assert 'ошибка [BAD_ARGS]' in bad_args['content'][0]['text']
    # неизвестная база — BAD_REQUEST
    bad_db = _call(server, 'find_objects', mask='Х', db='неттакой')
    assert bad_db.get('isError')
    assert 'ошибка [BAD_REQUEST]' in bad_db['content'][0]['text']


def test_internal_error_is_not_a_user_request(tmp_path_factory, monkeypatch):
    """Приёмка feedback п.1: внутренняя поломка — INTERNAL, а не BAD_REQUEST."""
    server = _server(tmp_path_factory)
    tool = next(t for t in mcp_server.TOOLS if t.name == 'find_objects')

    def boom(self, **kwargs):
        raise ValueError('too many values to unpack')

    monkeypatch.setattr(tool, 'fn', boom)
    res = _call(server, 'find_objects', mask='Х')
    assert res.get('isError')
    text = res['content'][0]['text']
    assert 'ошибка [INTERNAL]' in text and 'ValueError' in text


def test_bad_integer_argument_is_bad_args(tmp_path_factory):
    """Приведение типов аргументов на границе схемы: BAD_ARGS, а не INTERNAL."""
    server = _server(tmp_path_factory)
    res = _call(server, 'find_objects', mask='Х', limit='много')
    assert res.get('isError')
    text = res['content'][0]['text']
    assert 'ошибка [BAD_ARGS]' in text and 'limit' in text


def test_jsonrpc_roundtrip(tmp_path_factory):
    server = _server(tmp_path_factory)
    resp = server.handle(json.loads('{"jsonrpc":"2.0","id":9,'
                                    '"method":"notifications/initialized"}'))
    assert resp is None
    resp = server.handle({'jsonrpc': '2.0', 'id': 10, 'method': 'nope'})
    assert resp['error']['code'] == -32601


def _post(port, msg, path='/mcp'):
    req = urllib.request.Request(
        f'http://127.0.0.1:{port}{path}',
        data=json.dumps(msg).encode('utf-8'),
        headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.read()


def test_http_transport(tmp_path_factory):
    server = _server(tmp_path_factory)
    httpd, port = start_http_server(server, '127.0.0.1', 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, body = _post(port, {'jsonrpc': '2.0', 'id': 1,
                                    'method': 'initialize'})
        assert status == 200
        assert 'instructions' in json.loads(body)['result']
        status, _ = _post(port, {'jsonrpc': '2.0',
                                 'method': 'notifications/initialized'})
        assert status == 202
        status, body = _post(port, {'jsonrpc': '2.0', 'id': 2,
                                    'method': 'tools/call',
                                    'params': {'name': 'find_objects',
                                               'arguments': {'mask': 'Справочник1'}}})
        assert status == 200
        assert 'Справочник.Справочник1' in json.loads(body)['result']['content'][0]['text']
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_streamable_http_get_stream(tmp_path_factory):
    # клиенты Streamable HTTP (Claude) открывают SSE-поток через GET /mcp
    server = _server(tmp_path_factory)
    httpd, port = start_http_server(server, '127.0.0.1', 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/mcp',
                                    timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get('Content-Type') == 'text/event-stream'
            # legacy SSE-клиенты получают endpoint; streamable игнорируют его
            assert resp.readline().decode().strip() == 'event: endpoint'
            assert 'session_id=' in resp.readline().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_sse_transport(tmp_path_factory):
    server = _server(tmp_path_factory)
    httpd, port = start_http_server(server, '127.0.0.1', 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/sse',
                                    timeout=5) as sse:
            assert sse.readline().decode().strip() == 'event: endpoint'
            data = sse.readline().decode().strip()
            sid = data.split('session_id=')[1]
            assert sse.readline() == b'\n'  # разделитель события
            status, _ = _post(port, {'jsonrpc': '2.0', 'id': 7,
                                     'method': 'tools/list'},
                              path=f'/messages?session_id={sid}')
            assert status == 202
            assert sse.readline().decode().strip() == 'event: message'
            payload = json.loads(sse.readline().decode().split('data: ', 1)[1])
            assert payload['id'] == 7 and 'tools' in payload['result']
    finally:
        httpd.shutdown()
        httpd.server_close()


# -- несколько баз одновременно: алиасы, переключение, параметр db -------

def _make_db(tmp_path_factory, name):
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / name)
    write_db(dump, db, source_file=name + '.cf')
    return db


def _two_dbs(tmp_path_factory):
    """Основная база и «расширение» с объектом, которого нет в основной."""
    main_db = _make_db(tmp_path_factory, 'основная.sqlite')
    ext_db = _make_db(tmp_path_factory, 'расширение.sqlite')
    conn = sqlite3.connect(ext_db)
    conn.execute(
        'INSERT INTO meta_object(source_id, ord, path, type, name, type_ru, '
        'header_json) VALUES (1, 99, ?, ?, ?, ?, ?)',
        ('DataProcessor/ДопОбработка', 'DataProcessor', 'ДопОбработка',
         'Обработка', '{}'))
    conn.commit()
    conn.close()
    return main_db, ext_db


def test_multidb_routing(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    assert list(server.dbs) == ['основная', 'расширение']
    assert server.active == 'основная'  # первая указанная — активная
    # объекта расширения нет в активной основной базе…
    miss = _call(server, 'find_objects', mask='ДопОбработка')
    assert 'ничего не найдено' in miss['content'][0]['text']
    # …но находится по явному алиасу (без переключения активной)
    hit = _call(server, 'find_objects', mask='ДопОбработка',
                db='расширение')
    assert 'Обработка.ДопОбработка' in hit['content'][0]['text']
    assert server.active == 'основная'
    # алиасы нечувствительны к регистру
    hit = _call(server, 'object_card', path='DataProcessor/ДопОбработка',
                db='РАСШИРЕНИЕ')
    assert 'ДопОбработка' in hit['content'][0]['text']
    # переключение активной базы — инструменты работают уже без db
    use = _call(server, 'db_use', alias='расширение')
    assert 'расширение' in use['content'][0]['text']
    hit = _call(server, 'find_objects', mask='ДопОбработка')
    assert 'Обработка.ДопОбработка' in hit['content'][0]['text']
    # check_query/sql тоже смотрят в выбранную базу
    ok = _call(server, 'check_query',
               text='ВЫБРАТЬ Т.СсылкаАтрибут ИЗ Справочник.Справочник1 КАК Т',
               db='основная')
    text = ok['content'][0]['text']
    # Ответ содержит заголовок базы 'основная' и 'OK'
    assert '=== база основная' in text and 'OK' in text
    res = _call(server, 'sql',
                query="SELECT path FROM meta_object WHERE name='ДопОбработка'",
                db='расширение')
    assert 'DataProcessor/ДопОбработка' in res['content'][0]['text']


def test_db_identifier_in_responses(tmp_path_factory):
    """Каждый ответ инструмента данных содержит идентификатор базы."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    
    # Запрос к активной базе (основная)
    res = _call(server, 'find_objects', mask='Справочник1')['content'][0]['text']
    assert '=== база основная' in res
    assert 'Справочник.Справочник1' in res
    
    # Запрос к указанной базе (расширение)
    res = _call(server, 'find_objects', mask='ДопОбработка',
                db='расширение')['content'][0]['text']
    assert '=== база расширение' in res
    assert 'Обработка.ДопОбработка' in res
    
    # SQL тоже содержит идентификатор
    res = _call(server, 'sql', query='SELECT COUNT(*) AS n FROM meta_object')['content'][0]['text']
    assert '=== база основная' in res
    assert 'n' in res
    
    # Инструменты управления базами НЕ содержат идентификатор (они сами управляют базами)
    res = _call(server, 'db_list')['content'][0]['text']
    assert '=== база' not in res  # db_list уже содержит алиасы в своём формате


def test_db_star_queries_every_base_at_once(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    # db='*' — инструмент выполняется по всем открытым базам сразу
    res = _call(server, 'find_objects', mask='ДопОбработка',
                db='*')['content'][0]['text']
    assert '=== база основная' in res and '=== база расширение' in res
    assert 'Обработка.ДопОбработка' in res  # нашлась во второй базе
    assert server.active == 'основная'  # активная база не меняется
    # '*' по пустому серверу — та же ошибка, что у обычного вызова
    _call(server, 'db_close', alias='основная')
    _call(server, 'db_close', alias='расширение')
    err = _call(server, 'find_objects', mask='Тест', db='*')
    assert err.get('isError') and 'нет открытых баз' in err['content'][0]['text']


def test_compare_object(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    same = _call(server, 'compare_object', path='Catalog/Справочник1',
                 db_left='основная',
                 db_right='расширение')['content'][0]['text']
    assert 'Различий нет' in same
    only = _call(server, 'compare_object', path='DataProcessor/ДопОбработка',
                 db_left='основная',
                 db_right='расширение')['content'][0]['text']
    assert 'объект есть только в базе «расширение»' in only
    miss = _call(server, 'compare_object', path='Catalog/НетТакого',
                 db_left='основная',
                 db_right='расширение')['content'][0]['text']
    assert 'не найден ни в базе «основная»' in miss
    # неизвестный алиас — ошибка, а не пустой отчёт
    bad = _call(server, 'compare_object', path='Catalog/Справочник1',
                db_left='основная', db_right='неттакой')
    assert bad.get('isError') and 'не открыта' in bad['content'][0]['text']


def test_compare_object_shows_field_and_type_diff(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    conn = sqlite3.connect(ext_db)
    oid = conn.execute("SELECT id FROM meta_object "
                       "WHERE path='Catalog/Справочник1'").fetchone()[0]
    conn.execute('INSERT INTO meta_attribute (object_id, ord, name, type_str) '
                 'VALUES (?, 99, ?, ?)', (oid, 'лст_НовыйРеквизит', 'Строка(20)'))
    conn.execute("UPDATE meta_attribute SET type_str='Число' "
                 "WHERE object_id=? AND name='СсылкаАтрибут'", (oid,))
    conn.commit()
    conn.close()
    server = McpServer([main_db, ext_db])
    out = _call(server, 'compare_object', path='Справочник.Справочник1',
                db_left='основная',
                db_right='расширение')['content'][0]['text']
    assert 'только в базе «расширение»: лст_НовыйРеквизит: Строка(20)' in out
    # тип показан в русской точечной форме, как в остальных инструментах
    assert 'тип Ссылка: Справочник.Справочник1 -> Число' in out


def test_compare_object_json_pages_cover_all_diffs(tmp_path_factory):
    """Приёмка feedback п.1: объединение страниц = все различия без пропусков."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    conn = sqlite3.connect(ext_db)
    oid = conn.execute("SELECT id FROM meta_object "
                       "WHERE path='Catalog/Справочник1'").fetchone()[0]
    for i in range(45):
        conn.execute(
            'INSERT INTO meta_attribute (object_id, ord, name, type_str)'
            ' VALUES (?, ?, ?, ?)',
            (oid, 100 + i, f'лст_Реквизит{i:02d}', 'Строка'))
    conn.commit()
    conn.close()
    server = McpServer([main_db, ext_db])

    ids, offset = [], 0
    while True:
        raw = _call(server, 'compare_object', path='Catalog/Справочник1',
                    db_left='основная', db_right='расширение',
                    limit=10, offset=offset,
                    format='json')['content'][0]['text']
        env = json.loads(raw)
        assert env['tool'] == 'compare_object' and env['status'] == 'ok'
        assert env['db']['alias'] == 'основная'
        assert env['data']['db_right']['alias'] == 'расширение'
        assert env['completeness']['total'] == 45
        ids += [it['id'] for it in env['data']['items']]
        offset = env['completeness']['next_offset']
        if offset is None:
            break
    assert len(ids) == 45 and len(set(ids)) == 45

    # текстовый режим: итог и продолжение в футуре
    out = _call(server, 'compare_object', path='Catalog/Справочник1',
                db_left='основная', db_right='расширение',
                limit=10)['content'][0]['text']
    assert 'Различия (всего 45):' in out
    assert 'есть ещё 35 — следующий вызов с offset=10' in out


def test_method_diff_tool_sections(tmp_path_factory):
    """Приёмка feedback п.2: только Экспорт — исполняемое тело не изменено."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    conn = sqlite3.connect(ext_db)
    conn.execute("UPDATE method SET is_export=1 WHERE name='Тест'")
    conn.commit()
    conn.close()
    server = McpServer([main_db, ext_db])
    out = _call(server, 'method_diff', path='Catalog/Справочник1',
                code_name='obj', name='Тест',
                db_left='основная',
                db_right='расширение')['content'][0]['text']
    assert 'Экспорт: не задан -> задан' in out
    assert 'Исполняемый текст: без изменений' in out


def test_extension_diff(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    out = _call(server, 'extension_diff', extension_db='расширение',
                base_db='основная')['content'][0]['text']
    assert 'Новые объекты расширения (1)' in out
    assert 'Обработка.ДопОбработка' in out
    assert 'Заимствованные объекты' in out
    assert 'Справочник.Справочник1' in out
    # корень тестовой базы — конфигурация, а не расширение: честное предупреждение
    assert 'не расширение конфигурации' in out


def test_extension_diff_intercept_matrix(tmp_path_factory):
    """Feedback п.3: матрица перехват→цель→изменение между двумя релизами."""
    ext_db = _make_db(tmp_path_factory, 'расш.sqlite')
    old_db = _make_db(tmp_path_factory, 'старая.sqlite')
    new_db = _make_db(tmp_path_factory, 'новая.sqlite')
    for db in (old_db, new_db):
        conn = sqlite3.connect(db)
        _add_method(conn, 'Catalog/Справочник1', 'obj', 'ОбработатьРезервы1',
                    'Процедура ОбработатьРезервы1()\n    А = 1;\n'
                    'КонецПроцедуры', 10)
        _add_method(conn, 'Catalog/Справочник1', 'obj', 'Прочее',
                    'Процедура Прочее()\n    В = 3;\nКонецПроцедуры', 11)
        conn.close()
    # новый релиз: изменился только соседний метод модуля
    conn = sqlite3.connect(new_db)
    conn.execute("UPDATE method SET body='Процедура Прочее()\n    В = 300;\n"
                 "КонецПроцедуры' WHERE name='Прочее'")
    conn.commit()
    conn.close()
    conn = sqlite3.connect(ext_db)
    _add_method(conn, 'Catalog/Справочник1', 'obj', 'ОбработатьРезервы1',
                'Процедура ОбработатьРезервы1()\n    // вставка\n'
                'КонецПроцедуры', 20, dirs='&После("ОбработатьРезервы1")')
    conn.close()
    server = McpServer([ext_db, old_db, new_db])
    out = _call(server, 'extension_diff', extension_db='расш',
                base_db='старая',
                base_db_new='новая')['content'][0]['text']
    assert 'Новый релиз основной конфигурации' in out
    assert '&После("ОбработатьРезервы1")' in out
    assert 'вставляет код после целевого метода' in out
    # приёмка: цель не изменилась между релизами, хотя соседний метод изменился
    assert 'цель между релизами: без изменений' in out
    # без base_db_new матрица остаётся, но колонки релизов нет
    out_old = _call(server, 'extension_diff', extension_db='расш',
                    base_db='старая')['content'][0]['text']
    assert '&После("ОбработатьРезервы1")' in out_old
    assert 'цель между релизами' not in out_old


def test_db_management_tools(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer(main_db)  # строка тоже принимается (одна база)
    lst = _call(server, 'db_list')['content'][0]['text']
    assert '* основная' in lst and 'объектов:' in lst
    # db_open на ходу: вторая база открывается и становится активной
    opened = _call(server, 'db_open', path=ext_db, alias='расш')
    assert 'расш' in opened['content'][0]['text']
    assert server.active == 'расш'
    # повторное открытие того же файла — тот же алиас, без дублей
    again = _call(server, 'db_open', path=ext_db)
    assert 'расш' in again['content'][0]['text']
    assert list(server.dbs) == ['основная', 'расш']
    # алиас из имени файла, совпадениям — суффикс; новая база становится активной
    third = _make_db(tmp_path_factory, 'основная.sqlite')
    _call(server, 'db_open', path=third)
    assert 'основная_2' in server.dbs and server.active == 'основная_2'
    # db_list помечает активную
    lst = _call(server, 'db_list')['content'][0]['text']
    assert '* основная_2 —' in lst
    assert ' основная —' in lst and ' расш —' in lst
    # неизвестный алиас — ошибка со списком открытых
    bad = _call(server, 'db_use', alias='неттакой')
    assert bad.get('isError') and 'не открыта' in bad['content'][0]['text']
    # вернули активную и закрываем: сначала неактивную, потом активную
    _call(server, 'db_use', alias='расш')
    closed = _call(server, 'db_close', alias='основная_2')
    assert 'закрыта' in closed['content'][0]['text']
    closed = _call(server, 'db_close')  # активная ('расш')
    assert 'закрыта' in closed['content'][0]['text']
    assert server.active == 'основная'
    # закрыли последнюю — инструменты сообщают открыть базу
    _call(server, 'db_close')
    assert server.dbs == {} and server.active is None
    err = _call(server, 'find_objects', mask='Тест')
    assert err.get('isError') and 'нет открытых баз' in err['content'][0]['text']


def test_db_open_rejects_bad_files(tmp_path_factory):
    server = McpServer(_make_db(tmp_path_factory, 'т.sqlite'))
    miss = _call(server, 'db_open', path=str(tmp_path_factory.mktemp('x') / 'нет.db'))
    assert miss.get('isError') and 'не найден' in miss['content'][0]['text']
    # sqlite-файл без таблицы meta_object — не база знаний
    foreign = str(tmp_path_factory.mktemp('y') / 'чужая.db')
    conn = sqlite3.connect(foreign)
    conn.execute('CREATE TABLE t (x)')
    conn.close()
    bad = _call(server, 'db_open', path=foreign)
    assert bad.get('isError') and 'не база знаний' in bad['content'][0]['text']
    assert foreign not in [d['path'] for d in server.dbs.values()]
    # занятый алиас
    busy = _call(server, 'db_open',
                 path=_make_db(tmp_path_factory, 'вторая.sqlite'),
                 alias='т')
    assert busy.get('isError') and 'занят' in busy['content'][0]['text']


def test_resolve_dbs(tmp_path, capsys):
    one = tmp_path / 'одна.db'
    two = tmp_path / 'две.db'
    one.write_bytes(b'x')
    two.write_bytes(b'x')
    assert mcp_server.resolve_dbs([str(one), str(two)]) == [str(one), str(two)]
    with pytest.raises(SystemExit) as exc:
        mcp_server.resolve_dbs([str(one), str(tmp_path / 'нет.db')])
    assert exc.value.code == 2
    assert 'не найден' in capsys.readouterr().err


# -- запуск без пути: проверка и автопоиск базы --------------------------

def test_resolve_db_explicit(tmp_path, capsys):
    db = tmp_path / 't.sqlite'
    db.write_bytes(b'x')
    assert resolve_db(str(db)) == str(db)
    with pytest.raises(SystemExit) as exc:
        resolve_db(str(tmp_path / 'нет.sqlite'))
    assert exc.value.code == 2
    assert 'не найден' in capsys.readouterr().err


def test_resolve_db_last_db(tmp_path, monkeypatch):
    # last_db из конфига имеет приоритет над автопоиском
    db = tmp_path / 'база.sqlite'
    db.write_bytes(b'x')
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'last_db': str(db)}), encoding='utf-8')
    monkeypatch.setattr('confdb.config.CONFIG_PATH', str(cfg))
    empty = tmp_path / 'empty'
    empty.mkdir()
    monkeypatch.chdir(empty)
    assert resolve_db(None) == str(db)


def test_resolve_db_autofind(tmp_path, monkeypatch, capsys):
    # без конфига (свежая установка) база находится обходом каталогов
    monkeypatch.setattr('confdb.config.CONFIG_PATH', str(tmp_path / 'нет.json'))
    monkeypatch.setattr(mcp_server, '_scan_roots', lambda: [str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        resolve_db(None)
    assert exc.value.code == 2
    assert 'не найдена' in capsys.readouterr().err
    (tmp_path / 'db').mkdir()
    one = tmp_path / 'db' / 'одна.sqlite'
    one.write_bytes(b'x')
    assert resolve_db(None) == str(one)
    two = tmp_path / 'вторая.db'
    two.write_bytes(b'x')
    with pytest.raises(SystemExit) as exc:
        resolve_db(None)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert str(one) in err and str(two) in err


def test_find_db_candidates_dedup(tmp_path, monkeypatch):
    # db/ и _out/ просматриваются, повторы и каталоги не попадают в список
    monkeypatch.setattr(mcp_server, '_scan_roots', lambda: [str(tmp_path)])
    (tmp_path / 'db').mkdir()
    (tmp_path / '_out').mkdir()
    (tmp_path / 'a.db').write_bytes(b'x')
    (tmp_path / 'db' / 'b.sqlite').write_bytes(b'x')
    (tmp_path / '_out' / 'c.db').write_bytes(b'x')
    (tmp_path / 'каталог.db').mkdir()
    found = mcp_server.find_db_candidates()
    assert found == [str(tmp_path / 'a.db'),
                     str(tmp_path / 'db' / 'b.sqlite'),
                     str(tmp_path / '_out' / 'c.db')]


# -- тесты групп конфигураций ------------------------------------------------

def _get_text(result):
    """Извлекает текст из результата вызова инструмента."""
    if isinstance(result, dict) and 'content' in result:
        return result['content'][0]['text']
    return str(result)


def test_group_create_and_list(tmp_path_factory):
    server = _server(tmp_path_factory)
    # Создаём группу
    result = _call(server, 'group_create', name='тестовая группа')
    text = _get_text(result)
    assert 'группа создана' in text
    assert 'тестовая группа' in text
    # Список групп
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert 'тестовая группа' in text
    assert '0 баз' in text


def test_group_add_and_remove_db(tmp_path_factory):
    server = _server(tmp_path_factory)
    # Получаем реальный алиас базы
    db_alias = list(server.dbs.keys())[0]
    # Открываем ту же базу под вторым алиасом
    db_path = server.dbs[db_alias]['path']
    server.open_db(db_path, alias='db2')
    # Создаём группу и добавляем базы
    _call(server, 'group_create', name='группа1')
    result = _call(server, 'group_add_db', group='группа1', db=db_alias)
    text = _get_text(result)
    assert 'добавлена в группу' in text
    result = _call(server, 'group_add_db', group='группа1', db='db2')
    text = _get_text(result)
    assert 'добавлена в группу' in text
    # Проверяем список
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert 'группа1 (2 баз)' in text
    # Убираем одну базу
    result = _call(server, 'group_remove_db', group='группа1', db='db2')
    text = _get_text(result)
    assert 'удалена из группы' in text
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert 'группа1 (1 баз)' in text


def test_group_use(tmp_path_factory):
    server = _server(tmp_path_factory)
    _call(server, 'group_create', name='группа1')
    _call(server, 'group_create', name='группа2')
    # Первая созданная группа становится активной
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert '* группа1' in text
    # Переключаем активную группу
    result = _call(server, 'group_use', group='группа2')
    text = _get_text(result)
    assert 'активная группа: группа2' in text
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert '* группа2' in text


def test_group_close(tmp_path_factory):
    server = _server(tmp_path_factory)
    _call(server, 'group_create', name='группа1')
    _call(server, 'group_create', name='группа2')
    result = _call(server, 'group_close', group='группа1')
    text = _get_text(result)
    assert 'группа группа1 удалена' in text
    groups = _call(server, 'group_list')
    text = _get_text(groups)
    assert 'группа1' not in text
    assert 'группа2' in text


def test_group_fanout_in_tools(tmp_path_factory):
    """Параметр group выполняет инструмент по всем базам группы."""
    server = _server(tmp_path_factory)
    db_alias = list(server.dbs.keys())[0]
    # Открываем ту же базу под вторым алиасом
    db_path = server.dbs[db_alias]['path']
    server.open_db(db_path, alias='db2')
    # Создаём группу с двумя базами
    _call(server, 'group_create', name='все базы')
    _call(server, 'group_add_db', group='все базы', db=db_alias)
    _call(server, 'group_add_db', group='все базы', db='db2')
    # Запрос с group — должен вернуть результаты из обеих баз
    result = _call(server, 'find_objects', mask='Справочник', group='все базы')
    text = _get_text(result)
    assert 'группа все базы / база' in text
    assert 'Справочник.Справочник1' in text


def test_group_star_fanout(tmp_path_factory):
    """group='*' выполняет инструмент по всем группам."""
    server = _server(tmp_path_factory)
    db_alias = list(server.dbs.keys())[0]
    # Открываем ту же базу под вторым алиасом
    db_path = server.dbs[db_alias]['path']
    server.open_db(db_path, alias='db2')
    # Создаём две группы
    _call(server, 'group_create', name='группа1')
    _call(server, 'group_add_db', group='группа1', db=db_alias)
    _call(server, 'group_create', name='группа2')
    _call(server, 'group_add_db', group='группа2', db='db2')
    # Запрос с group='*'
    result = _call(server, 'find_objects', mask='Справочник', group='*')
    text = _get_text(result)
    assert '=== группа группа1 ===' in text
    assert '=== группа группа2 ===' in text
    assert 'Справочник.Справочник1' in text


def test_group_priority_over_db(tmp_path_factory):
    """Параметр group имеет приоритет над db."""
    server = _server(tmp_path_factory)
    db_alias = list(server.dbs.keys())[0]
    # Открываем ту же базу под вторым алиасом
    db_path = server.dbs[db_alias]['path']
    server.open_db(db_path, alias='db2')
    _call(server, 'group_create', name='группа1')
    _call(server, 'group_add_db', group='группа1', db=db_alias)
    _call(server, 'group_add_db', group='группа1', db='db2')
    # Указаны и group, и db — group должен победить
    result = _call(server, 'find_objects', mask='Справочник', group='группа1', db=db_alias)
    text = _get_text(result)
    # Должны вернуться результаты из обеих баз группы, а не только из db
    assert 'группа группа1 / база' in text


def test_group_header_in_response(tmp_path_factory):
    """Заголовки ответов идентифицируют группу при работе с группой."""
    server = _server(tmp_path_factory)
    db_alias = list(server.dbs.keys())[0]
    _call(server, 'group_create', name='моя группа')
    _call(server, 'group_add_db', group='моя группа', db=db_alias)
    _call(server, 'group_use', group='моя группа')
    # Запрос к активной группе
    result = _call(server, 'find_objects', mask='Справочник')
    text = _get_text(result)
    assert 'группа моя группа / база' in text


# -- несколько групп одновременно -------------------------------------------

def _grouped_server(tmp_path_factory):
    """Сервер, запущенный сразу с двумя группами из РАЗНЫХ баз."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    return (McpServer(groups=[('унф', [main_db]), ('бп', [ext_db])]),
            main_db, ext_db)


def test_server_starts_with_several_groups(tmp_path_factory):
    """Деление на группы доходит до сервера при запуске (--group, TUI)."""
    server, _main, _ext = _grouped_server(tmp_path_factory)
    assert server.groups == {'унф': ['основная'], 'бп': ['расширение']}
    assert server.active_group == 'унф' and server.active == 'основная'
    listing = _get_text(_call(server, 'db_list'))
    assert '[в группах: унф]' in listing and '[в группах: бп]' in listing
    groups = _get_text(_call(server, 'group_list'))
    assert '* унф' in groups and '  бп' in groups


def test_group_queries_stay_separate(tmp_path_factory):
    """group=<имя> — запрос только к своей группе; без group — активная база."""
    server, _main, _ext = _grouped_server(tmp_path_factory)
    # объекта второй группы нет в активной базе: fan-out по всем открытым
    # базам не происходит
    miss = _get_text(_call(server, 'find_objects', mask='ДопОбработка'))
    assert 'ничего не найдено' in miss
    # явный запрос ко второй группе находит его и называет группу
    hit = _get_text(_call(server, 'find_objects', mask='ДопОбработка',
                          group='бп'))
    assert 'Обработка.ДопОбработка' in hit
    assert '=== группа бп / база расширение' in hit
    # имя группы регистронезависимо
    assert 'ДопОбработка' in _get_text(
        _call(server, 'find_objects', mask='ДопОбработка', group='БП'))
    # group='*' — обе группы, каждая под своим заголовком
    both = _get_text(_call(server, 'find_objects', mask='Справочник1',
                           group='*'))
    assert '=== группа унф ===' in both and '=== группа бп ===' in both


def test_group_use_switches_the_active_base(tmp_path_factory):
    server, _main, _ext = _grouped_server(tmp_path_factory)
    answer = _get_text(_call(server, 'group_use', group='бп'))
    assert 'активная группа: бп' in answer
    assert 'активная база: расширение' in answer
    assert server.active == 'расширение'
    # без group запрос идёт уже в базу новой активной группы
    hit = _get_text(_call(server, 'find_objects', mask='ДопОбработка'))
    assert 'Обработка.ДопОбработка' in hit
    assert '=== группа бп / база расширение' in hit


def test_db_star_header_names_the_group(tmp_path_factory):
    server, _main, _ext = _grouped_server(tmp_path_factory)
    text = _get_text(_call(server, 'find_objects', mask='Справочник1', db='*'))
    assert '=== группа унф / база основная' in text
    assert '=== группа бп / база расширение' in text


def test_groups_and_loose_dbs_together(tmp_path_factory):
    """Отдельные базы вне групп открываются вместе с группами."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    loose = _make_db(tmp_path_factory, 'внешняя.sqlite')
    server = McpServer([loose], groups=[('унф', [main_db, ext_db])])
    assert list(server.dbs) == ['основная', 'расширение', 'внешняя']
    assert server.active == 'основная' and server.active_group == 'унф'
    assert server.groups_of('внешняя') == []
    text = _get_text(_call(server, 'find_objects', mask='Справочник1',
                           db='внешняя'))
    assert text.startswith('=== база внешняя')


def test_base_of_two_groups_is_named_in_both(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer(groups=[('а', [main_db]), ('б', [main_db, ext_db])])
    assert server.groups_of('основная') == ['а', 'б']
    text = _get_text(_call(server, 'find_objects', mask='Справочник1',
                           db='основная'))
    assert text.startswith('=== группы а, б / база основная')


def test_add_group_paths_replaces_membership(tmp_path_factory):
    server = _server(tmp_path_factory)
    alias = list(server.dbs)[0]
    path = server.dbs[alias]['path']
    missing = os.path.join(os.path.dirname(path), 'нет.db')
    name, aliases, errors = server.add_group_paths('группа', [path, missing])
    assert (name, aliases) == ('группа', [alias])
    assert len(errors) == 1 and 'не найден' in errors[0]
    assert server.active_group == 'группа'
    # повтор того же имени (регистр не важен) задаёт состав заново, а не плодит
    # вторую группу; открытая база остаётся открытой
    name, aliases, errors = server.add_group_paths('ГРУППА', [])
    assert (name, aliases, errors) == ('группа', [], [])
    assert list(server.groups) == ['группа'] and alias in server.dbs
    with pytest.raises(ValueError):
        server.add_group_paths('   ', [path])


def test_drop_group_keeps_a_base_another_group_needs(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    # один и тот же файл в двух группах — это один алиас
    server = McpServer(groups=[('а', [main_db]), ('б', [main_db, ext_db])])
    assert server.groups == {'а': ['основная'], 'б': ['основная', 'расширение']}
    name, closed = server.drop_group('а')
    assert (name, closed) == ('а', [])
    assert 'основная' in server.dbs and server.active_group == 'б'
    name, closed = server.drop_group('б')
    assert name == 'б' and sorted(closed) == ['основная', 'расширение']
    assert server.dbs == {} and server.groups == {}
    with pytest.raises(ValueError):
        server.drop_group('в')


def test_close_db_removes_it_from_groups(tmp_path_factory):
    server, main_db, _ext = _grouped_server(tmp_path_factory)
    server.close_db('основная')
    assert server.groups['унф'] == []
    # закрытая база не «воскресает» в группе при повторном открытии файла
    server.open_db(main_db)
    assert server.groups['унф'] == []


def test_group_specs_from_the_command_line():
    assert parse_group_spec('УНФ=D:\\a.db;D:\\b.db') == (
        'УНФ', ['D:\\a.db', 'D:\\b.db'])
    # путь может содержать '=': имя группы отделяет только ПЕРВЫЙ '='
    assert parse_group_spec('УНФ=D:\\db=1.sqlite') == (
        'УНФ', ['D:\\db=1.sqlite'])
    for bad in ('D:\\a.db', '=D:\\a.db', 'УНФ=', 'УНФ= ; '):
        with pytest.raises(ValueError):
            parse_group_spec(bad)
    # повтор флага с тем же именем (регистр не важен) складывает базы в группу
    assert collect_groups(['УНФ=D:\\a.db', 'унф=D:\\b.db',
                           'БП=D:\\c.db']) == [
        ('УНФ', ['D:\\a.db', 'D:\\b.db']), ('БП', ['D:\\c.db'])]
    assert collect_groups(None) == []


def test_resolve_groups_checks_files(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    assert resolve_groups([f'унф={main_db}', f'унф={ext_db}']) == [
        ('унф', [main_db, ext_db])]
    with pytest.raises(SystemExit):
        resolve_groups(['унф=D:\\нет\\такой.db'])


def test_main_opens_groups_from_cli(tmp_path_factory, monkeypatch, capsys):
    """--group доходит до сервера: запуск stdio печатает группы в stderr."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    assert mcp_server.main(['--group', f'унф={main_db}',
                            '--group', f'бп={ext_db}']) == 0
    err = capsys.readouterr().err
    assert 'группа унф: основная' in err
    assert 'группа бп: расширение' in err
    assert '[в группах: унф]' in err


def test_main_rejects_a_group_spec_without_a_name(monkeypatch):
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    with pytest.raises(SystemExit) as exc:
        mcp_server.main(['--group', 'D:\\нет-имени.db'])
    assert exc.value.code == 2


def test_startup_banner_in_a_pipe_is_utf8(tmp_path_factory):
    """MCP-клиент читает stderr из пайпа: баннер баз и групп обязан быть UTF-8.

    Внутри процесса capsys не воспроизводит кодовую страницу пайпа, поэтому
    проверка настоящая — отдельным процессом и по сырым байтам.
    """
    main_db, ext_db = _two_dbs(tmp_path_factory)
    proc = subprocess.run(
        [sys.executable, '-m', 'confdb.mcp_server',
         '--group', f'унф={main_db}', '--group', f'бп={ext_db}'],
        input=b'', capture_output=True)
    assert proc.returncode == 0
    err = proc.stderr.decode('utf-8')  # не cp1251 и не cp866
    assert 'группа унф: основная' in err
    assert '[в группах: бп]' in err


# -- пагинация поисковой выдачи ---------------------------------------------

_TOTAL_RE = re.compile(r'всего найдено (\d+)')
_METHOD_HINT = 'тело метода целиком — get_method'


def _text(server, tool, **args):
    """Текст ответа инструмента — так, как его видит клиент."""
    return _get_text(_call(server, tool, **args))


def _rows(text):
    """Строки выдачи: без заголовка базы, хвоста пагинации и подсказки."""
    return [ln for ln in text.splitlines()
            if ln and not ln.startswith(('===', '… ', _METHOD_HINT))]


def _total(text):
    return int(_TOTAL_RE.search(text).group(1))


def _walk_pages(server, tool, **args):
    """Вся выдача инструмента страницами по одной строке.

    Идёт по offset из хвоста ответа и останавливается на «это все результаты»:
    если порядок нестабилен, страницы начинают повторяться или терять строки,
    и сравнение с одноразовой выдачей это показывает.
    """
    rows, offset = [], 0
    while True:
        text = _text(server, tool, limit=1, offset=offset, **args)
        assert 'всего найдено' in text
        rows.extend(_rows(text))
        if 'это все результаты' in text:
            return rows
        assert f'следующий вызов с offset={offset + 1}' in text
        offset += 1
        assert offset <= 500


def test_page_helpers_clamp_and_word_the_note():
    """Потолок страницы, неотрицательный offset и формулировки хвоста."""
    assert mcp_server.page_limit(0) == 1
    assert mcp_server.page_limit(-5) == 1
    assert mcp_server.page_limit(10 ** 6) == mcp_server.MAX_PAGE_LIMIT == 200
    assert mcp_server.page_offset(-3) == 0
    # total_count, has_more и offset следующей порции — одной строкой
    assert mcp_server.page_note(13, 2, 2) == ('всего найдено 13; показано 3–4; '
                                              'есть ещё 9 — следующий вызов '
                                              'с offset=4')
    assert 'это все результаты' in mcp_server.page_note(4, 2, 2)
    assert 'за пределами' in mcp_server.page_note(4, 10, 0)
    assert mcp_server.page_note(0, 0, 0) == 'всего найдено 0'


def test_find_objects_pages_cover_the_whole_result(tmp_path_factory):
    """Страницы по строке = один вызов с большим limit, без повторов и пропусков."""
    server = _server(tmp_path_factory)
    whole = _rows(_text(server, 'find_objects', mask='', limit=200))
    assert len(whole) == 13
    assert _walk_pages(server, 'find_objects', mask='') == whole

    first = _text(server, 'find_objects', mask='', limit=2)
    assert 'всего найдено 13; показано 1–2' in first
    assert 'есть ещё 11 — следующий вызов с offset=2' in first
    second = _text(server, 'find_objects', mask='', limit=2, offset=2)
    assert 'показано 3–4' in second
    assert not set(_rows(first)) & set(_rows(second))
    tail = _text(server, 'find_objects', mask='', limit=2, offset=12)
    assert len(_rows(tail)) == 1 and 'это все результаты' in tail


def test_find_objects_type_filter_applies_to_every_match(tmp_path_factory):
    """Фильтр type= связан со всей OR-группой совпадений, а не с её последней веткой.

    Без скобок вокруг OR объект находился веткой name LIKE и попадал в выдачу
    при любом type=, т.е. фильтр молча не работал — а total_count считал бы
    другое число строк, чем показывал список.
    """
    server = _server(tmp_path_factory)
    assert 'Документ.ЗаказПокупателя' in _text(server, 'find_objects',
                                               mask='ЗаказПокупателя',
                                               type='Document')
    assert 'ничего не найдено' in _text(server, 'find_objects',
                                        mask='ЗаказПокупателя', type='Catalog')


def test_find_field_and_find_methods_page(tmp_path_factory):
    server = _server(tmp_path_factory)
    fields = _text(server, 'find_field', name='', limit=200)
    assert _total(fields) == 15
    assert _walk_pages(server, 'find_field', name='') == _rows(fields)

    methods = _text(server, 'find_methods', mask='', limit=200)
    assert _total(methods) == 3
    assert _walk_pages(server, 'find_methods', mask='') == _rows(methods)


def test_body_search_totals_do_not_collide_in_the_cache(tmp_path_factory):
    """Кэш итогов различает поиски: игла входит в ключ, а не только SQL.

    С приставным FTS-индексом игла уходит во временную таблицу совпадений, и
    текст запроса у двух разных поисков одинаков — без иглы в ключе второй
    поиск ответил бы итогом первого.
    """
    from confdb.db.writer import build_fts_index
    server = _server(tmp_path_factory)
    assert _total(_text(server, 'find_methods', text='КонецПроцедуры')) == 2
    assert _total(_text(server, 'find_methods', text='Тест')) == 1
    db = server.dbs[server.active]['path']
    server.close_db()

    build_fts_index(db, workers=2)
    indexed = McpServer(db)
    assert indexed.dbs[indexed.active]['fts_shards']
    assert _total(_text(indexed, 'find_methods', text='КонецПроцедуры')) == 2
    assert _total(_text(indexed, 'find_methods', text='Тест')) == 1
    indexed.close_db()


def test_find_skd_pages(tmp_path_factory):
    """Запросов СКД в fixture нет — добавляем три и листаем их."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf')
    conn = sqlite3.connect(db)
    oid = conn.execute("SELECT id FROM meta_object "
                       "WHERE path='Document/ЗаказПокупателя'").fetchone()[0]
    for ord_ in range(3):
        conn.execute('INSERT INTO skd_query (object_id, ord, query) '
                     'VALUES (?, ?, ?)',
                     (oid, ord_, f'ВЫБРАТЬ Т.Порция{ord_} '
                                 'ИЗ Документ.ЗаказПокупателя КАК Т'))
    conn.commit()
    conn.close()

    server = McpServer(db)
    whole = _rows(_text(server, 'find_skd', mask='ВЫБРАТЬ', limit=200))
    assert len(whole) == 3 and _total(
        _text(server, 'find_skd', mask='ВЫБРАТЬ')) == 3
    assert _walk_pages(server, 'find_skd', mask='ВЫБРАТЬ') == whole
    server.close_db()


def test_find_xdto_pages_types_then_properties(tmp_path_factory):
    """Склейка: сначала все типы, потом свойства — offset считает их одним списком."""
    server = _server(tmp_path_factory)
    whole = _rows(_text(server, 'find_xdto', mask='', limit=200))
    types = [ln for ln in whole if ' — тип ' in ln]
    props = [ln for ln in whole if ' — тип ' not in ln]
    assert len(types) == 2 and len(props) == 4
    assert whole == types + props
    assert '(типов 2, свойств 4)' in _text(server, 'find_xdto', mask='')
    # страница, начинающаяся ровно со свойств
    assert _rows(_text(server, 'find_xdto', mask='', limit=2,
                       offset=2)) == props[:2]
    assert _walk_pages(server, 'find_xdto', mask='') == whole


def test_refs_of_pages_each_list(tmp_path_factory):
    """У каждой из двух секций refs_of свой итог, а offset общий."""
    server = _server(tmp_path_factory)
    assert _text(server, 'refs_of', path='Catalog/Справочник1').count(
        'всего найдено') == 2

    path = 'Catalog/Справочник1'
    full = _text(server, 'refs_of', path=path, direction='forward', limit=200)
    listed = [p.strip() for p in
              full.splitlines()[1].split(': ', 1)[1].split(', ')]
    assert len(listed) == 2

    one = _text(server, 'refs_of', path=path, direction='forward', limit=1)
    assert 'всего найдено 2; показано 1–1' in one
    assert 'следующий вызов с offset=1' in one
    rest = _text(server, 'refs_of', path=path, direction='forward',
                 limit=1, offset=1)
    assert rest.splitlines()[1].split(': ', 1)[1].strip() == listed[1]
    assert 'это все результаты' in rest


def test_offset_past_the_end_says_so(tmp_path_factory):
    """Слишком большой offset — не «ничего не найдено»: поиск что-то нашёл."""
    server = _server(tmp_path_factory)
    text = _text(server, 'find_objects', mask='Справочник1', offset=500)
    assert 'за пределами' in text and 'всего найдено 2' in text
    assert 'ничего не найдено' in _text(server, 'find_objects',
                                        mask='НетТакогоОбъекта', offset=10)


def test_page_size_is_capped_at_200(tmp_path_factory):
    """limit больше потолка не растягивает ответ: страница — 200 строк."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf')
    conn = sqlite3.connect(db)
    oid = conn.execute("SELECT id FROM meta_object "
                       "WHERE path='Catalog/Справочник1'").fetchone()[0]
    conn.executemany('INSERT INTO meta_attribute '
                     '(object_id, ord, name, type_str, tabular) '
                     "VALUES (?, ?, ?, 'Число', NULL)",
                     [(oid, 1000 + i, f'СинтетическоеПоле{i:03}')
                      for i in range(250)])
    conn.commit()
    conn.close()

    server = McpServer(db)
    page = _text(server, 'find_field', name='СинтетическоеПоле', limit=10 ** 6)
    assert len(_rows(page)) == 200
    assert 'всего найдено 250; показано 1–200' in page
    assert 'есть ещё 50 — следующий вызов с offset=200' in page
    tail = _text(server, 'find_field', name='СинтетическоеПоле',
                 limit=10 ** 6, offset=200)
    assert len(_rows(tail)) == 50 and 'это все результаты' in tail
    server.close_db()


# -- отпечаток исходного файла ------------------------------------------------

def test_configuration_info_names_the_source_fingerprint(tmp_path_factory):
    """SHA-256 исходника виден в configuration_info (полный) и в db_list (короткий)."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 't.sqlite')
    write_db(dump, db, source_file='t.cf', source_sha256='ab' * 32,
             source_size=885012556)
    server = McpServer(db)
    info = _text(server, 'configuration_info')
    assert f'SHA-256 исходника: {"ab" * 32} (885012556 байт)' in info
    listed = _text(server, 'db_list')
    assert f'SHA-256 {"ab" * 8}…' in listed
    server.close_db()


def test_configuration_info_of_a_base_without_fingerprint(tmp_path_factory):
    """База, собранная до появления отпечатка: сказано, что его нет, а не пусто."""
    server = _server(tmp_path_factory)
    info = _text(server, 'configuration_info')
    assert 'SHA-256 исходника: не сохранён' in info
    assert '--force' in info
    # в короткую строку db_list нечего писать
    assert 'SHA-256' not in _text(server, 'db_list')


def _server_with_role(tmp_path_factory, rights_text=ROLE_RIGHTS):
    """Сервер на фикстуре с ролью: цель-объект, цель-ТЧ и цель-реквизит."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    _write(os.path.join(_role_dir(dump), 'Role.0.c1brace'), rights_text)
    db = str(tmp_path_factory.mktemp('db') / 'r.sqlite')
    write_db(dump, db, source_file='r.cf')
    return McpServer(db)


def test_role_rights_names_targets_of_all_three_kinds(tmp_path_factory):
    server = _server_with_role(tmp_path_factory)
    text = _text(server, 'role_rights', role='ТестоваяРоль')
    assert 'Роль.ТестоваяРоль' in text
    assert 'целей 4' in text
    assert 'явных записей прав 5' in text
    # объект, его табличная часть и его реквизит — разные цели
    assert 'Справочник.Справочник1 (флаги цели 0/0) — записей 2' in text
    assert 'Документ.ЗаказПокупателя, табличная часть Товары' in text
    assert 'Справочник.Справочник1, реквизит СсылкаАтрибут' in text
    # две цели с одним uuid различимы только флагами записи — флаги показаны
    assert '(флаги цели 0/0)' in text and '(флаги цели 1/1)' in text
    # право — это uuid (или имя из RIGHT_NAMES, если есть); значение — как в файле роли
    assert f'{RIGHT_READ[:8]}=1' in text
    # адресация подобъекта, текст RLS и шаблоны видны
    assert 'подобъект №-2' in text
    assert 'ГДЕ Пользователь = &ТекущийПользователь' in text
    assert 'Шаблоны RLS: ДляОбъекта(ПолеОбъекта)' in text
    assert 'всего найдено 4 (целей)' in text
    server.close_db()


def test_role_rights_pages_targets(tmp_path_factory):
    server = _server_with_role(tmp_path_factory)
    first = _text(server, 'role_rights', role='ТестоваяРоль', limit=2)
    assert 'показано 1–2' in first and 'следующий вызов с offset=2' in first
    second = _text(server, 'role_rights', role='ТестоваяРоль', limit=2, offset=2)
    assert 'показано 3–4' in second and 'это все результаты' in second
    # страницы не пересекаются: последние цели не попали в первую
    assert 'табличная часть Товары' not in first
    assert 'табличная часть Товары' in second
    server.close_db()


def test_role_rights_tells_unavailable_from_unset(tmp_path_factory):
    """Нет файла прав — это «данные недоступны», а не «права не заданы»."""
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    _role_dir(dump)                       # роль есть, Role.0.c1brace — нет
    db = str(tmp_path_factory.mktemp('db') / 'r.sqlite')
    write_db(dump, db, source_file='r.cf')
    server = McpServer(db)
    text = _text(server, 'role_rights', role='ТестоваяРоль')
    assert 'данные недоступны' in text
    assert 'права роли не заданы' not in text
    # object_rights называет такие роли: иначе пустой список читается как запрет
    card = _text(server, 'object_rights', path='Catalog/Справочник1')
    assert 'явных записей прав на этот объект нет' in card
    assert 'у 1 из 1 ролей права недоступны' in card
    server.close_db()


def test_object_rights_lists_roles_of_object_and_its_fields(tmp_path_factory):
    server = _server_with_role(tmp_path_factory)
    text = _text(server, 'object_rights', path='Catalog/Справочник1')
    assert 'Роль.ТестоваяРоль' in text
    assert 'реквизит СсылкаАтрибут' in text
    assert 'всего найдено 1 (ролей)' in text
    # русский точечный путь роли и фильтр по одной роли
    one = _text(server, 'object_rights', path='Справочник.Справочник1',
                role='Роль.ТестоваяРоль')
    assert 'Роль.ТестоваяРоль' in one and 'реквизит СсылкаАтрибут' in one
    assert 'роль не найдена: НетТакойРоли' in _text(
        server, 'object_rights', path='Catalog/Справочник1', role='НетТакойРоли')
    server.close_db()


def test_unstamped_and_newer_bases_are_refused_too(tmp_path_factory):
    """База без штампа ревизии и база более нового извлекателя — разные отказы.

    Базы, собранные до появления штампа (2026-10-08), имеют user_version=0:
    их ревизию сервер не знает и говорит об этом, вместо того чтобы показать
    пустые права или упасть на отсутствующей таблице.
    """
    dump = str(tmp_path_factory.mktemp('dump'))
    make_dump(dump)
    db = str(tmp_path_factory.mktemp('db') / 'nostamp.sqlite')
    write_db(dump, db, source_file='nostamp.cf')
    _stamp(db, 0)
    server = McpServer(db)
    text = _text(server, 'sql',
                 query='SELECT COUNT(*) FROM role_rights_state')
    assert 'без штампа ревизии' in text and '--force' in text, text
    assert 'no such' not in text and 'DB_SCHEMA' not in text, text
    server.close_db()

    newer = str(tmp_path_factory.mktemp('db') / 'newer.sqlite')
    write_db(dump, newer, source_file='newer.cf')
    _stamp(newer, SCHEMA_VERSION + 1)
    server = McpServer(newer)
    text = _text(server, 'find_objects', mask='')
    assert 'более новым извлекателем' in text, text
    assert 'обновите 1confdb-knw' in text
    server.close_db()


def test_fanout_sections_an_outdated_base(tmp_path_factory):
    """Групповой вызов: устаревшая база даёт свою секцию, а не роняет ответ.

    Замечание аудита 2026-10-08: sql(group=…) к role_rights_state возвращал
    «ошибка [DB_SCHEMA]: no such table» ЦЕЛИКОМ, хотя основная база группы
    таблицу имела — исключение одной базы уносило секции остальных.
    """
    main_db, ext_db = _two_dbs(tmp_path_factory)
    _stamp(ext_db, SCHEMA_VERSION - 1)
    server = McpServer([main_db, ext_db])
    _call(server, 'group_create', name='профиль')
    _call(server, 'group_add_db', group='профиль', db='основная')
    _call(server, 'group_add_db', group='профиль', db='расширение')

    text = _text(server, 'sql', group='профиль',
                 query='SELECT COUNT(*) FROM role_rights_state')
    assert 'no such table' not in text and 'DB_SCHEMA' not in text, text
    main_part, ext_part = text.split('расширение', 1)
    assert 'база устарела' not in main_part      # вторая база отвечает штатно
    assert 'база устарела' in ext_part and '--force' in ext_part

    star = _text(server, 'find_objects', db='*', mask='Справочник')
    main_part, ext_part = star.split('расширение', 1)
    assert 'Справочник.Справочник1' in main_part
    assert 'база устарела' in ext_part
    server.close_db()


def _drop_table(db, table):
    """Убирает таблицу из базы, не трогая штамп ревизии схемы.

    Так получается база, которая проходит гейт ревизий, но отказывает на
    запросе: отказ одной базы в групповом вызове обязан остаться её секцией.
    """
    conn = sqlite3.connect(db)
    conn.execute(f'DROP TABLE {table}')
    conn.commit()
    conn.close()


_ROLE_COUNT = 'SELECT COUNT(*) FROM role_rights_state'


def _group_with_a_broken_base(tmp_path_factory):
    """Группа «профиль» из двух баз: у «расширения» нет role_rights_state."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    _drop_table(ext_db, 'role_rights_state')
    return _profile_group(main_db, ext_db)


def _profile_group(main_db, ext_db):
    server = McpServer([main_db, ext_db])
    _call(server, 'group_create', name='профиль')
    _call(server, 'group_add_db', group='профиль', db='основная')
    _call(server, 'group_add_db', group='профиль', db='расширение')
    return server


def _assert_partial(text, result):
    """Общее для ветвей fan-out: частичный ответ — не ошибка, отказ в секции."""
    assert not result.get('isError'), text       # частичный ответ — не отказ
    main_part, ext_part = text.split('расширение', 1)
    assert 'COUNT(*)' in main_part               # основная база ответила
    assert 'no such table' not in main_part, text
    assert 'ошибка [DB_SCHEMA]' in ext_part and 'no such table' in ext_part
    assert 'баз с ошибкой 1 из 2: расширение' in text


def test_fanout_sections_a_failing_base(tmp_path_factory):
    """Отказ одной базы не уносит секции остальных: групповой вызов частичный.

    Замечание аудита 2026-10-08: исключение первой же базы выбрасывалось из
    Tool.run наружу, и клиент получал isError вместо ответа — годные секции
    других баз пропадали вместе с ним.
    """
    server = _group_with_a_broken_base(tmp_path_factory)
    result = _call(server, 'sql', group='профиль', query=_ROLE_COUNT)
    _assert_partial(_get_text(result), result)
    server.close_db()


def test_fanout_db_star_sections_a_failing_base(tmp_path_factory):
    """db='*': отказ базы тоже остаётся её секцией (ветвь без групп)."""
    server = _group_with_a_broken_base(tmp_path_factory)
    result = _call(server, 'sql', db='*', query=_ROLE_COUNT)
    _assert_partial(_get_text(result), result)
    server.close_db()


def test_fanout_group_star_sections_a_failing_base(tmp_path_factory):
    """group='*': секции идут под заголовком группы, отказ — в своей секции."""
    server = _group_with_a_broken_base(tmp_path_factory)
    result = _call(server, 'sql', group='*', query=_ROLE_COUNT)
    text = _get_text(result)
    _assert_partial(text, result)
    assert '=== группа профиль ===' in text
    server.close_db()


def test_fanout_all_bases_failed_is_an_error(tmp_path_factory):
    """Отказали ВСЕ базы — это отказ вызова: isError, но секции на месте."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    for db in (main_db, ext_db):
        _drop_table(db, 'role_rights_state')
    server = _profile_group(main_db, ext_db)

    result = _call(server, 'sql', group='профиль', query=_ROLE_COUNT)
    text = _get_text(result)
    assert result.get('isError'), text
    assert 'баз с ошибкой 2 из 2: основная, расширение' in text
    assert text.count('ошибка [DB_SCHEMA]') == 2   # видно, что сломалось в каждой
    server.close_db()


def test_fanout_without_failures_has_no_error_line(tmp_path_factory):
    """Ни одна база не отказала — итоговой строки об ошибках нет вовсе."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = _profile_group(main_db, ext_db)
    for args in ({'group': 'профиль'}, {'group': '*'}, {'db': '*'}):
        result = _call(server, 'sql', query=_ROLE_COUNT, **args)
        text = _get_text(result)
        assert not result.get('isError'), text
        assert 'баз с ошибкой' not in text, text
        assert text.count('COUNT(*)') == 2, text   # обе базы ответили
    server.close_db()


def test_failure_note_marks_a_locked_base_as_transient():
    """Занятая база помечена транзитной: тот же запрос может пройти повторно."""
    locked = mcp_server._failure_note(
        sqlite3.OperationalError('database is locked'))
    assert '[DB_LOCKED]' in locked and 'можно повторить' in locked
    schema = mcp_server._failure_note(
        sqlite3.OperationalError('no such table: role_rights_state'))
    assert '[DB_SCHEMA]' in schema and 'можно повторить' not in schema


def test_format_diagnostic_returns_structured_error():
    """Единый формат диагностики: инструмент, база, ошибка, что сделать."""
    err = sqlite3.OperationalError('no such table: role_rights_state')
    diag = mcp_server.format_diagnostic('sql', 'test_db', err)
    assert 'инструмент: sql' in diag
    assert 'база: test_db' in diag
    assert '[DB_SCHEMA]' in diag
    assert 'что сделать:' in diag
    assert 'пересоберите базу' in diag

    # с сервером — добавляется путь
    server = McpServer([])
    server.dbs['mybase'] = {'path': '/path/to/db.sqlite'}
    diag_with_path = mcp_server.format_diagnostic('find_objects', 'mybase', err, server)
    assert 'база: mybase (/path/to/db.sqlite)' in diag_with_path

    # DB_LOCKED — другая рекомендация
    locked_err = sqlite3.OperationalError('database is locked')
    diag_locked = mcp_server.format_diagnostic('sql', 'test_db', locked_err)
    assert '[DB_LOCKED]' in diag_locked
    assert 'повторите запрос' in diag_locked


# -- активная база в группе: конфигурация (.cf), а не расширение --------------

def test_group_active_prefers_configuration(tmp_path):
    """В группе активной становится конфигурация (.cf), даже если указана не первой."""
    cf = _typed_db(tmp_path, 'Конфигурация', 'Configuration')
    cfe = _typed_db(tmp_path, 'Расширение', 'ConfigurationExtension')
    # расширение указано ПЕРВЫМ — активной всё равно должна быть конфигурация
    server = McpServer(groups=[('БП', [cfe, cf])])
    assert server.dbs[server.active]['root_type'] == 'Configuration'
    assert server.active == 'Конфигурация'
    server.close_all()


def test_group_active_single_base(tmp_path):
    """Если база в группе одна — активна она (любого типа)."""
    cfe = _typed_db(tmp_path, 'Расширение', 'ConfigurationExtension')
    server = McpServer(groups=[('ТолькоРасш', [cfe])])
    assert server.active == 'Расширение'
    server.close_all()


def test_use_group_prefers_configuration(tmp_path):
    """group_use активирует конфигурацию группы, а не её первую базу."""
    cf = _typed_db(tmp_path, 'Конфигурация', 'Configuration')
    cfe = _typed_db(tmp_path, 'Расширение', 'ConfigurationExtension')
    server = McpServer(groups=[('БП', [cfe, cf])])
    server.create_group('Пустая')
    server.use_group('Пустая')
    server.use_group('БП')
    assert server.active == 'Конфигурация'
    server.close_all()


def test_db_list_hints_explicit_target_when_multiple(tmp_path_factory):
    """При нескольких базах db_list напоминает указывать db/group явно."""
    db1 = _make_db(tmp_path_factory, 'первая.sqlite')
    db2 = _make_db(tmp_path_factory, 'вторая.sqlite')
    server = McpServer([db1, db2])
    assert 'указывайте цель явно' in server.db_list()
    server.close_all()
    # одна база — напоминания нет
    server1 = McpServer([db1])
    assert 'указывайте цель явно' not in server1.db_list()
    server1.close_all()


def test_primer_explicit_target_rule():
    """PRIMER велит явно указывать базу при нескольких базах/группах."""
    assert 'При нескольких базах явно задавайте db=алиас или group=имя' in mcp_server.PRIMER
    assert 'Приоритет group, затем db' in mcp_server.PRIMER


# -- полнота метаданных: значения перечислений и диагностика фильтра path ----

def test_object_card_enum_values(tmp_path_factory):
    """object_card печатает значения перечисления (раньше не печатал вовсе)."""
    server = _server(tmp_path_factory)
    text = server.object_card('Enum/ТестПеречисление')
    assert 'Значения (2)' in text
    assert 'Значение1' in text and 'Значение2' in text
    server.close_all()


class _FakeRows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


def test_enum_card_lines_synonym_and_empty_states():
    """Синоним показывается, когда отличается от имени; «нет» ≠ «не извлечено»."""
    import json

    from confdb.db.writer import ENUM_VALUES_KEY
    rows = [('Работа', 'Работа'), ('Отпуск', 'Основной отпуск')]

    def q_full(sql, args=()):
        return _FakeRows(rows)

    assert McpServer._enum_card_lines(q_full, 1, None) == \
        ['Значения (2): Работа; Отпуск (Основной отпуск)']

    def q_empty(sql, args=()):
        return _FakeRows([])

    hj0 = json.dumps({'header': [[ENUM_VALUES_KEY, '0', []]]})
    assert McpServer._enum_card_lines(q_empty, 1, hj0) == \
        ['Значения: не объявлено (перечисление пустое)']
    hj5 = json.dumps({'header': [[ENUM_VALUES_KEY, '5', []]]})
    assert 'не извлечено (объявлено 5)' in \
        McpServer._enum_card_lines(q_empty, 1, hj5)[0]


def test_refs_of_missing_object_diagnostic(tmp_path_factory):
    """Категория вместо пути объекта — «объект не найден», а не пустая выдача."""
    server = _server(tmp_path_factory)
    text = server.refs_of('Документ')
    assert 'объект не найден' in text
    assert 'find_objects' in text
    # существующий объект по-прежнему даёт обычные секции, а не отказ
    ok = server.refs_of('Catalog/Справочник1')
    assert 'объект не найден' not in ok
    assert 'Ссылается на' in ok
    server.close_all()


def test_skd_of_missing_object_diagnostic(tmp_path_factory):
    server = _server(tmp_path_factory)
    assert 'объект не найден' in server.skd_of('Документ')
    server.close_all()


def test_get_method_missing_object_diagnostic(tmp_path_factory):
    server = _server(tmp_path_factory)
    text = server.get_method('Документ', 'obj', 'Несуществующий')
    assert 'объект не найден' in text
    server.close_all()


# -- потоки: соединения шардов FTS, общее соединение, temp._fts_hits ---------


def _call_ok(server, tool, **args):
    """Текст успешного ответа: ошибка инструмента (isError) проваливает тест."""
    result = _call(server, tool, **args)
    text = _get_text(result)
    assert not result.get('isError'), text
    return text


def _in_thread(fn):
    """Выполняет fn() в отдельном потоке и возвращает его результат.

    Исключение потока пробрасывается сюда: вызов из чужого потока обязан
    работать так же, как из главного, а не падать или отвечать isError.
    """
    out = {}

    def worker():
        try:
            out['value'] = fn()
        except BaseException as err:  # noqa: BLE001 — ошибку забирает тест
            out['error'] = err

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(60)
    assert not thread.is_alive(), 'вызов в потоке не завершился'
    if 'error' in out:
        raise out['error']
    return out['value']


def _server_with_shards(tmp_path_factory):
    """Сервер над базой с приставными шарами FTS — штатный результат extract."""
    server = _server(tmp_path_factory)
    assert server.dbs[server.active]['fts_shards']
    return server


_NEEDLE = 'Справочник.Справочник1'
_NEEDLES = (_NEEDLE, 'ТаблицаЗначений')   # разные иглы — разные методы


def test_text_search_survives_a_thread_switch(tmp_path_factory):
    """Соединения шардов кэшируются в сервере — смена потока их не ломает.

    Шарды открываются лениво в первом вызвавшем потоке и остаются в
    info['fts_conn'], а HTTP-транспорт (ThreadingHTTPServer) и TUI вызывают
    сервер из своих. Без check_same_thread=False второй поток получал
    sqlite3.ProgrammingError «SQLite objects created in a thread…».
    """
    server = _server_with_shards(tmp_path_factory)
    try:
        main = _call_ok(server, 'find_methods', text=_NEEDLE)
        assert 'ОбщийМодуль1' in main
        assert server.dbs[server.active]['fts_conn']  # соединения в кэше
        other = _in_thread(
            lambda: _call_ok(server, 'find_methods', text=_NEEDLE))
        assert other.splitlines() == main.splitlines()
        # и обратно: кэш, созданный в чужом потоке, служит главному
        assert _call_ok(server, 'find_methods',
                        text=_NEEDLE).splitlines() == main.splitlines()
    finally:
        server.close_db()


def test_parallel_text_searches_keep_their_own_hits(tmp_path_factory):
    """temp._fts_hits одна на соединение — параллельные поиски не мешают друг другу.

    Два потока одновременно ищут свои иглы и обязаны получить ровно свою
    выдачу. Без сериализации вызовов один поиск пересоздаёт таблицу совпадений
    под другим — замер на этой базе: 18 сбоев из 40 раундов, типичный ответ
    «ошибка [DB_SCHEMA]: no such table: temp._fts_hits». Раундов десять, чтобы
    снятую блокировку тест ловил почти наверняка.
    """
    server = _server_with_shards(tmp_path_factory)
    try:
        expected = {n: _call_ok(server, 'find_methods', text=n)
                    for n in _NEEDLES}
        assert 'Экспортная' in expected[_NEEDLE]
        assert 'Закрытая' in expected['ТаблицаЗначений']
        assert expected[_NEEDLE] != expected['ТаблицаЗначений']

        for _round in range(10):
            results, errors = {}, []
            gate = threading.Barrier(len(_NEEDLES))

            def search(needle):
                try:
                    gate.wait(30)
                    results[needle] = _call_ok(server, 'find_methods',
                                               text=needle)
                except BaseException as err:  # noqa: BLE001
                    errors.append(err)

            threads = [threading.Thread(target=search, args=(n,), daemon=True)
                       for n in _NEEDLES]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
                assert not thread.is_alive(), 'поиск в потоке не завершился'
            assert not errors, errors
            assert results == expected
    finally:
        server.close_db()


def test_tool_calls_are_serialized(tmp_path_factory):
    """Инвариант «один вызов инструмента за раз» — общий для stdio, HTTP и TUI.

    Пока сервер занят (долгий запрос одного клиента), вызов из другого потока
    ждёт, а не входит: соединения баз и шардов, кэш подсчёта и temp._fts_hits
    на сервер общие. Блокировка взята напрямую, поэтому тест снимает защиту
    детерминированно — без неё первый же вызов прошёл бы сразу.
    """
    server = _server(tmp_path_factory)
    busy = threading.Event()

    def long_request():
        with server._lock:          # «долгий запрос» другого клиента
            busy.set()
            time.sleep(0.4)

    holder = threading.Thread(target=long_request, daemon=True)
    holder.start()
    assert busy.wait(5), 'блокировка сервера не занята'

    done = threading.Event()

    def call():
        _call_ok(server, 'find_methods', text=_NEEDLE)
        done.set()

    started = time.monotonic()
    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    assert not done.wait(0.1), 'вызов прошёл, хотя сервер занят другим потоком'
    holder.join(5)
    assert done.wait(5), 'вызов не дождался освобождения сервера'
    assert time.monotonic() - started >= 0.3
    caller.join(5)
    server.close_db()


def test_text_search_survives_switching_bases(tmp_path_factory):
    """Кэш шардов принадлежит своей базе: db_open/db_use/db_close его не путают."""
    main_db = _make_db(tmp_path_factory, 'основная.sqlite')
    ext_db = _make_db(tmp_path_factory, 'расширение.sqlite')
    server = McpServer(main_db)
    try:
        first = _call_ok(server, 'find_methods', text=_NEEDLE)
        _call_ok(server, 'db_open', path=ext_db)
        assert server.dbs['расширение']['fts_shards']
        # поиск в неактивной базе по явному db — свои шарды
        assert 'ОбщийМодуль1' in _call_ok(server, 'find_methods',
                                          text=_NEEDLE, db='расширение')
        _call_ok(server, 'db_use', alias='расширение')
        assert 'ОбщийМодуль1' in _in_thread(
            lambda: _call_ok(server, 'find_methods', text=_NEEDLE))
        _call_ok(server, 'db_close', alias='расширение')
        # первая база цела: та же выдача, что до всех переключений
        assert _in_thread(lambda: _call_ok(
            server, 'find_methods', text=_NEEDLE)).splitlines() \
            == first.splitlines()
        assert server.dbs['основная']['fts_conn']
    finally:
        server.close_db()


def test_http_parallel_text_searches(tmp_path_factory):
    """HTTP: ThreadingHTTPServer даёт поток на запрос — поиск по телам в каждом.

    Два POST /mcp с разными иглами уходят одновременно; ответ каждого обязан
    совпадать с тем, что даёт прямой вызов того же инструмента.
    """
    server = _server_with_shards(tmp_path_factory)
    httpd, port = start_http_server(server, '127.0.0.1', 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        expected = {n: _call_ok(server, 'find_methods', text=n)
                    for n in _NEEDLES}
        results, errors = {}, []
        gate = threading.Barrier(len(_NEEDLES))

        def post(msg_id, needle):
            try:
                gate.wait(30)
                status, body = _post(port, {
                    'jsonrpc': '2.0', 'id': msg_id, 'method': 'tools/call',
                    'params': {'name': 'find_methods',
                               'arguments': {'text': needle}}})
                assert status == 200, status
                result = json.loads(body)['result']
                assert not result.get('isError'), result
                results[needle] = result['content'][0]['text']
            except BaseException as err:  # noqa: BLE001
                errors.append(err)

        threads = [threading.Thread(target=post, args=(i, n), daemon=True)
                   for i, n in enumerate(_NEEDLES)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
            assert not thread.is_alive(), 'HTTP-запрос не завершился'
        assert not errors, errors
        assert results == expected
    finally:
        httpd.shutdown()
        httpd.server_close()
        server.close_db()


# ---------------------------------------------------------------------------
# Hot reload: живой сервер подхватывает инкрементальное обновление базы
# ---------------------------------------------------------------------------

def test_hot_reload_after_dump_update(tmp_path):
    from confdb.dump import build_db, update_db
    from test_dump import NS, make_dump_dir, _w
    dump = str(tmp_path / 'cfg')
    os.makedirs(dump)
    make_dump_dir(dump)
    db = str(tmp_path / 'hot.sqlite')
    build_db(dump, db, workers=1, build_fts=False, log=lambda *a: None)
    server = McpServer(db)
    try:
        # до обновления объекта нет; кэш счётчиков заполняется
        before = _call(server, 'find_objects',
                       mask='НовыйСправочник')['content'][0]['text']
        assert 'НовыйСправочник' not in before
        # внешнее обновление при открытом сервере (LLM правит выгрузку)
        _w(dump, 'Catalogs/НовыйСправочник.xml',
           '<?xml version="1.0" encoding="UTF-8"?>\n'
           '<MetaDataObject %s version="2.20">\n'
           '\t<Catalog uuid="12345678-0000-0000-0000-000000000001">\n'
           '\t\t<Properties><Name>НовыйСправочник</Name></Properties>\n'
           '\t\t<ChildObjects/>\n'
           '\t</Catalog>\n'
           '</MetaDataObject>' % NS)
        update_db(dump, db, workers=1, rebuild_fts=False,
                  log=lambda *a: None)
        # тот же сервер, то же соединение — видит новый объект и новый модуль
        after = _call(server, 'find_objects',
                      mask='НовыйСправочник')['content'][0]['text']
        assert 'НовыйСправочник' in after
        _w(dump, 'CommonModules/ОбщийМодуль1/Ext/Module.bsl',
           'Функция ДобавленнаяФункция() Экспорт\n\tВозврат 1;\nКонецФункции')
        update_db(dump, db, workers=1, rebuild_fts=False,
                  log=lambda *a: None)
        methods = _call(server, 'find_methods',
                        mask='ДобавленнаяФункция')['content'][0]['text']
        assert 'ДобавленнаяФункция' in methods
        # кэш BslContext тоже сброшен: семантическая проверка видит новый метод
        sem = _call(server, 'check_syntax', semantic=True,
                    path='CommonModule/ОбщийМодуль1',
                    code_name='obj')['content'][0]['text']
        assert 'ДобавленнаяФункция' in sem or 'синтаксических ошибок нет' in sem
    finally:
        server.close_db()


def test_pidfile_written_and_removed(tmp_path):
    """Pidfile сервера — метка для confdb update (живой сервер)."""
    from confdb.dump.update import read_server_pidfile
    dump_dir = str(tmp_path / 'cfg')
    os.makedirs(dump_dir)
    from test_dump import make_dump_dir
    make_dump_dir(dump_dir)
    from confdb.dump import build_db
    db = str(tmp_path / 'pf.sqlite')
    build_db(dump_dir, db, workers=1, build_fts=False, log=lambda *a: None)
    assert read_server_pidfile(db) is None
    server = McpServer(db)
    try:
        created = mcp_server._write_pidfiles(server, 8765)
        assert len(created) == 1
        info = read_server_pidfile(db)
        assert info and info['pid'] == os.getpid() and info['port'] == 8765
        mcp_server._remove_pidfiles(created)
        assert read_server_pidfile(db) is None
    finally:
        server.close_db()


# ---------- замечания LLM 2026-11-30 (поиск/подписки/сводка/check_syntax) ----------

def test_find_methods_literal_quotes_and_dot(tmp_path_factory):
    """Буквальный фрагмент с кавычками и точкой не ломает FTS5 (отзыв 2026-11-30)."""
    from confdb.db.writer import build_fts_index
    server, db = _server_no_fts(tmp_path_factory)
    server.close_db()
    conn = sqlite3.connect(db)
    conn.execute("UPDATE method SET body = body || char(10) || 'Стр = \"Отбор.Услуга\";'")
    conn.commit()
    conn.close()
    build_fts_index(db, workers=2)
    server = McpServer(db)
    out = _call_ok(server, 'find_methods', text='"Отбор.Услуга"')
    assert 'Отбор.Услуга' in out
    server.close_db()


def test_object_card_subscription_source_filter_and_page(tmp_path_factory):
    """Фильтр источников подписки отвечает о вхождении объекта; limit листает."""
    server = _server(tmp_path_factory)
    p = 'Подписка на событие.ПодпискаТест'
    hit = _call_ok(server, 'object_card', path=p, source='ТипТест')
    assert 'ТипТест' in hit and 'НЕ входит' not in hit
    miss = _call_ok(server, 'object_card', path=p, source='Документ.НетТакого')
    assert 'НЕ входит' in miss
    page = _call_ok(server, 'object_card', path=p, limit=1)
    assert 'ТипТест' in page and '1 из 2 не распознано' in page
    empty = _call_ok(server, 'object_card', path=p, limit=1, offset=1)
    assert 'страница offset=1' in empty and 'нет на этой странице' in empty


def test_config_diff_summary_label_module_count(tmp_path_factory):
    """Сводка config_diff честно называет счётчик (отзыв 2026-11-30)."""
    main_db, ext_db = _two_dbs(tmp_path_factory)
    server = McpServer([main_db, ext_db])
    out = _call_ok(server, 'config_diff', db_left='основная', db_right='расширение')
    assert 'Объекты с изменившимся количеством модулей' in out
    assert 'Изменённых объектов:' not in out
    server.close_db()


def test_config_diff_json_pins_paginated_snapshots(tmp_path_factory):
    main_db, ext_db = _two_dbs(tmp_path_factory)
    with sqlite3.connect(main_db) as conn:
        conn.execute('UPDATE source SET file_sha256=?', ('a' * 64,))
    with sqlite3.connect(ext_db) as conn:
        conn.execute('UPDATE source SET file_sha256=?, skipped_objects=1', ('b' * 64,))
        conn.execute("UPDATE method SET body=body || '\n// правка' WHERE name='Тест'")
    server = McpServer([main_db, ext_db])
    args = dict(db_left='основная', db_right='расширение', mode='detailed', limit=1)
    expect = {'основная': 'aaaa', 'расширение': 'bbbb'}
    page = json.loads(_call_ok(server, 'config_diff', **args, format='json', expect=expect))
    assert page['status'] == 'incomplete'
    assert page['source']['file_sha256'] == 'a' * 64
    assert page['data']['db_right']['source']['skipped_objects'] == 1
    assert page['completeness']['next_offset'] == 1
    assert page['data']['items'][0]['path'] == 'Catalog/Справочник1'
    assert page['data']['items'][0]['sections'] == {'methods': 1}
    text = _call_ok(server, 'config_diff', **args, offset=1)
    assert 'показано 2–2' in text and 'это все результаты' in text
    text = _call_ok(server, 'config_diff', **args, offset=100)
    assert 'offset=100 за пределами списка' in text
    with sqlite3.connect(ext_db) as conn:
        conn.execute('UPDATE source SET file_sha256=?', ('c' * 64,))
        conn.execute("UPDATE meta_attribute SET type_str='Число' WHERE name='СсылкаАтрибут'")
    bad = _call(server, 'config_diff', **args, expect=expect)
    assert bad.get('isError') and 'снимок не соответствует ожидаемому' in bad['content'][0]['text']
    page = json.loads(_call_ok(server, 'config_diff', **args, format='json'))
    assert page['data']['items'][0]['sections'] == {'attrs': 1, 'methods': 1}
    server.close_all()


def test_check_syntax_schema_documents_scenarios(tmp_path_factory):
    """file_path описывает syntax_check_dirs; path — снимок из базы (отзыв 2026-11-30)."""
    server = _server(tmp_path_factory)
    resp = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    tool = next(t for t in resp['result']['tools'] if t['name'] == 'check_syntax')
    props = tool['inputSchema']['properties']
    assert 'syntax_check_dirs' in props['file_path'].get('description', '')
    assert 'Снимок модуля в базе' in props['path']['description']
    server.close_db()


def test_find_objects_russian_dotted_mask(tmp_path_factory):
    """find_objects принимает русский точечный путь, как object_card (отзыв 2026-11-30)."""
    server = _server(tmp_path_factory)
    out = _call_ok(server, 'find_objects', mask='Справочник.Справочник1')
    assert 'Справочник1' in out
    # и английскую слэш-форму тоже
    out2 = _call_ok(server, 'find_objects', mask='Catalog/Справочник1')
    assert 'Справочник1' in out2
    server.close_db()


