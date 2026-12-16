"""Один печатный макет в двух источниках, обновление и каскадная очистка FTS."""
import hashlib
import json
import sqlite3

import pytest

from confdb import cf_update
from confdb.db import writer
from confdb.dump.build import build_db
from confdb.dump.update import update_db
from confdb.mcp_server import McpServer
from test_parity import make_cf_tree, make_xml_dump

XML = """<document xmlns="http://v8.1c.ru/8.2/data/spreadsheet"
 xmlns:v8="http://v8.1c.ru/8.1/data/core">
<columns><size>2</size></columns><rowsItem><index>0</index><row>
<c><c><f>1</f><tl><v8:item><v8:lang>ru</v8:lang>
<v8:content>Счёт [Номер]</v8:content></v8:item></tl></c></c>
<c><c><f>2</f><parameter>Цена</parameter></c></c></row></rowsItem>
<templateMode>true</templateMode><height>1</height>
<namedItem><name>Шапка</name><area><type>Rows</type><beginRow>0</beginRow>
<endRow>0</endRow></area></namedItem>
<namedItem><name>Итого</name><area><type>Columns</type><beginColumn>1</beginColumn>
<endColumn>1</endColumn></area></namedItem>
<format><fillType>Template</fillType></format><format><fillType>Parameter</fillType></format>
<picture><index>1</index><picture>YWJj</picture></picture>
</document>""".encode()

MXL = b'MOXCEL\x00\x08\x00\x01\x00\x0a\x00\xef\xbb\xbf' + (
    '{8,1,10,{"ru","ru",1,1,"ru","Русский","Русский",1},{128,72},{0},0,'
    '{0,0},{0,0},{0,0},{0,0},{0,0},{0,0},1,2,1,0,0,2,0,{16,1,{1,1,{"ru","Счёт [Номер]"}},0},'
    '1,{16,2,{1,1,{"","Цена"}},0},{2,0,00000000-0000-0000-0000-000000000000,0},'
    '1,0,0,0,0,0,0,0,0,{0},{0},{0},{2,"Итого",{1,{2,1,-1,1,-1,'
    '00000000-0000-0000-0000-000000000000},0},"Шапка",{1,{1,-1,0,-1,0,'
    '00000000-0000-0000-0000-000000000000},0}},"",{{0}},'
    '{0,-1,-1,-1,-1,00000000-0000-0000-0000-000000000000},0,0,0,0,0,0,0,1,0,1,'
    '2,{32768,2},{32768,1},0,0,0,0,2,{3,3,{-1}},{3,3,{-3}},1,{4,3,{0},"",-1,-1,0,'
    '{{#base64:YWJj}},0},0,0,"",0,{0},0,0,0,1,0}').encode()
NAME = 'ОсновнаяСхемаКомпоновкиДанных'
PATH = 'Report/Отчет1/Template/' + NAME


def test_structure_hash():
    from confdb._mxl import project_document, read_bytes
    a, b = [project_document(read_bytes(raw)) for raw in (XML, MXL)]
    assert a['metadata']['structureSha256'] == b['metadata']['structureSha256']
    assert a['metadata']['sourceSha256'] != b['metadata']['sourceSha256']
    assert a['analysis'] == b['analysis']


def test_binary_note_search():
    from confdb._mxl.binary_mxl import parse_cell
    from confdb._mxl.model import Document, Row
    from confdb._mxl import text_items
    cell = parse_cell([32, 0, [1, 1, ['ru', 'Пояснение']], 1,
                       [[16, 1], 6, 1, 1, 21, -21, 0, 0, 200, 80, 0, 1]])
    doc = Document(rows=[Row(index=1, cells=[(2, cell)])])
    assert list(text_items(doc)) == [(1, 2, 'ru', 'note', 'Пояснение')]


@pytest.mark.parametrize('dump', [True, False])
def test_mxl_extract_and_update(tmp_path, dump):
    tree = tmp_path / 'tree'
    tree.mkdir()
    db = str(tmp_path / 'mxl.db')
    if dump:
        make_xml_dump(str(tree))
        root = tree / 'Reports' / 'Отчет1' / 'Templates'
        header = root / (NAME + '.xml')
        header.write_text(header.read_text(encoding='utf-8').replace(
            'DataCompositionSchema', 'SpreadsheetDocument'), encoding='utf-8')
        template = root / NAME / 'Ext' / 'Template.xml'
        template.write_bytes(XML)
        build_db(str(tree), db, workers=1, build_fts=False)

        def refresh():
            update_db(str(tree), db, rebuild_fts=False)
    else:
        make_cf_tree(str(tree))
        template = tree / PATH / 'Template.mxl'
        template.write_bytes(MXL)
        writer.write_db(str(tree), db, source_file='test.cf', source_sha256='a', build_fts=False)

        def refresh():
            cf_update.update_cf_tree(str(tree), db, source_file='test.cf',
                                     source_sha256=hashlib.sha256(template.read_bytes()).hexdigest(),
                                     rebuild_fts=False)

    conn = sqlite3.connect(db)
    server = McpServer(db)
    try:
        q = conn.execute
        original, data, digest, error = q('SELECT original,document_json,sha256,error FROM mxl_documents').fetchone()
        assert error is None and original == template.read_bytes()
        assert digest == hashlib.sha256(original).hexdigest()
        spec = json.loads(data)
        assert spec['mode'] == 'full' and spec['schemaVersion'] == 2
        assert 'YWJj' not in data
        assert q('SELECT data FROM mxl_resources').fetchall() == [(b'abc',)]
        assert q('SELECT COUNT(*) FROM mxl_area_parameters').fetchone()[0] == 3
        assert q('SELECT name,kind FROM mxl_parameters ORDER BY col_index').fetchall() == [
            ('Номер', 'template'), ('Цена', 'parameter')]
        assert NAME in server.find_mxl(path='Report/Отчет1', parameter='Цена', area='Итого', text='счёт')
        assert NAME not in server.find_mxl(parameter='Номер', area='Итого')
        assert 'Цена' in server.mxl_of(PATH)
        assert 'Итого' in server.mxl_of(PATH, section='areas')
        assert 'Счёт' in server.mxl_of(PATH, section='text')
        template.write_bytes(original.replace('Счёт'.encode(), 'Платёж'.encode()))
        refresh()
        assert q("SELECT count(*) FROM mxl_text_fts WHERE mxl_text_fts MATCH 'счёт'").fetchone()[0] == 0
        assert q("SELECT count(*) FROM mxl_text_fts WHERE mxl_text_fts MATCH 'Платёж'").fetchone()[0] == 1
        assert q('SELECT COUNT(*) FROM mxl_area_parameters').fetchone()[0] == 3
        template.write_bytes(b'<broken' if dump else b'MOXCEL')
        refresh()
        assert q('SELECT error FROM mxl_documents').fetchone()[0]
        for table in ('mxl_areas', 'mxl_parameters', 'mxl_area_parameters', 'mxl_resources', 'mxl_text'):
            assert q(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
        assert q("SELECT count(*) FROM mxl_text_fts WHERE mxl_text_fts MATCH 'Платёж'").fetchone()[0] == 0
        assert not q('PRAGMA foreign_key_check').fetchall()
    finally:
        server.close_all()
        conn.close()
