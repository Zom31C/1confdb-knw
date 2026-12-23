"""Чтение схем СКД из базы (skd_schema, ревизия 18) и частичный режим запросов.

Полный XML схемы хранится в базе при извлечении, поэтому папка выгрузки не
нужна. Частичный режим query:<id> описывает только текст запроса из skd_query.
"""

import sqlite3

import pytest

from confdb import skd_tools


def connection():
    conn = sqlite3.connect(':memory:')
    conn.executescript(
        'CREATE TABLE source(file);'
        'CREATE TABLE meta_object(id, path);'
        'CREATE TABLE skd_query(id, object_id, ord, query);'
        'CREATE TABLE skd_schema(id, object_id, xml, sha256);'
        'INSERT INTO meta_object VALUES(1, "Report/Тест");'
        'INSERT INTO skd_query VALUES(2, 1, 0, "ВЫБРАТЬ &Код КАК Код");')
    conn.execute('INSERT INTO source VALUES(?)', ('t.cf',))
    return conn


def test_skd_query_partial_mode():
    """query:<id> — частичное описание только из текста запроса (без схемы)."""
    pytest.importorskip('skd_builder')
    conn = connection()
    assert skd_tools.read(conn, 'query:2')['parameters'] == ['Код']
    assert skd_tools.read(conn, 'query:2')['partial'] is True
    with pytest.raises(ValueError):
        skd_tools.read(conn, 'query:2', 'settings')


def test_skd_schema_search_and_read_from_db():
    """Полная схема ищется и читается из базы без папки выгрузки."""
    skd = pytest.importorskip('skd_builder')
    conn = connection()
    xml = skd.build({'query': 'ВЫБРАТЬ &Дата КАК Период'}).decode('utf-8')
    conn.execute('INSERT INTO skd_schema VALUES(1, 1, ?, "sha")', (xml,))
    found = skd_tools.search(conn, 'Тест')
    assert found['total'] == 1
    assert found['items'][0]['path'] == 'Report/Тест'
    assert skd_tools.read(conn, 'Report/Тест')['parameters'] == ['Дата']
    # признак query присутствует в схеме
    assert skd_tools.search(conn, '', 'query')['total'] == 1
    # неизвестный путь — внятная ошибка, а не обращение к файлу
    with pytest.raises(ValueError):
        skd_tools.read(conn, 'Report/Нет')


def test_skd_search_empty_without_schemas():
    """Без схем в базе поиск пуст (частичный режим — только явный query:<id>)."""
    conn = connection()
    assert skd_tools.search(conn)['total'] == 0