"""Чтение полной схемы и частичное представление запросов без обращения к платформе."""

import sqlite3

import pytest

from confdb import skd_tools


def connection(folder):
    conn = sqlite3.connect(':memory:')
    conn.executescript('CREATE TABLE source(file); CREATE TABLE dump_file(path);'
                       'CREATE TABLE meta_object(id, path); CREATE TABLE skd_query(id, object_id, ord, query);'
                       'INSERT INTO meta_object VALUES(1, "Report/Тест");'
                       'INSERT INTO skd_query VALUES(2, 1, 0, "ВЫБРАТЬ &Код КАК Код");')
    conn.execute('INSERT INTO source VALUES(?)', (str(folder),))
    return conn


def test_skd_query_only(tmp_path):
    conn = connection(tmp_path)
    assert skd_tools.search(conn)['items'][0]['path'] == 'query:2'
    pytest.importorskip('skd_builder')
    assert skd_tools.read(conn, 'query:2')['parameters'] == ['Код']
    with pytest.raises(ValueError):
        skd_tools.read(conn, 'query:2', 'settings')


def test_skd_xml(tmp_path):
    skd = pytest.importorskip('skd_builder')
    conn = connection(tmp_path)
    (tmp_path / 'ConfigDumpInfo.xml').write_text(
        '<Metadata name="Report.Тест.Template.Основная.Template"/>', encoding='utf-8')
    path = 'Reports/Тест/Templates/Основная/Ext/Template.xml'
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_bytes(skd.build({'query': 'ВЫБРАТЬ &Дата КАК Период'}))
    (file.parents[1].with_suffix('.xml')).write_text('<TemplateType>DataCompositionSchema</TemplateType>')
    conn.execute('INSERT INTO dump_file VALUES(?)', (path,))
    assert skd_tools.search(conn, 'Тест')['items'][0]['path'] == path
    assert skd_tools.read(conn, path)['parameters'] == ['Дата']
    with pytest.raises(ValueError):
        skd_tools.read(conn, '../other.xml')
