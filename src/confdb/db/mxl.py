"""Табличные макеты 1С. Общая запись для файловой выгрузки и декодера cf."""
import json
import os

from .. import _mxl

SCHEMA = """
CREATE TABLE mxl_documents (
    id INTEGER PRIMARY KEY,
    object_id INTEGER NOT NULL UNIQUE REFERENCES meta_object(id) ON DELETE CASCADE,
    source_format TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    structure_sha256 TEXT,
    height INTEGER,
    column_count INTEGER,
    document_json TEXT,
    original BLOB NOT NULL,
    error TEXT,
    CHECK ((document_json IS NULL) = (error IS NOT NULL))
);
CREATE INDEX ix_mxl_sha ON mxl_documents(sha256);
CREATE INDEX ix_mxl_structure ON mxl_documents(structure_sha256);

CREATE TABLE mxl_areas (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES mxl_documents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    begin_row INTEGER, end_row INTEGER,
    begin_col INTEGER, end_col INTEGER,
    column_set TEXT
);
CREATE INDEX ix_mxl_areas_doc ON mxl_areas(document_id, name);
CREATE INDEX ix_mxl_areas_name ON mxl_areas(name, document_id);

CREATE TABLE mxl_parameters (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES mxl_documents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    row_index INTEGER NOT NULL,
    col_index INTEGER NOT NULL,
    column_set TEXT
);
CREATE INDEX ix_mxl_parameters_doc ON mxl_parameters(document_id, name);
CREATE INDEX ix_mxl_parameters_name ON mxl_parameters(name, document_id);

CREATE TABLE mxl_area_parameters (
    area_id INTEGER NOT NULL REFERENCES mxl_areas(id) ON DELETE CASCADE,
    parameter_id INTEGER NOT NULL REFERENCES mxl_parameters(id) ON DELETE CASCADE,
    PRIMARY KEY (area_id, parameter_id)
) WITHOUT ROWID;
CREATE INDEX ix_mxl_ap_parameter ON mxl_area_parameters(parameter_id, area_id);

CREATE TABLE mxl_resources (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES mxl_documents(id) ON DELETE CASCADE,
    sha256 TEXT,
    data BLOB,
    ref TEXT,
    CHECK ((sha256 IS NOT NULL AND data IS NOT NULL) OR ref IS NOT NULL),
    UNIQUE(document_id, sha256)
);
CREATE INDEX ix_mxl_resource_sha ON mxl_resources(sha256);

CREATE TABLE mxl_text (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES mxl_documents(id) ON DELETE CASCADE,
    row_index INTEGER, col_index INTEGER,
    language TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX ix_mxl_text_doc ON mxl_text(document_id, row_index, col_index);
CREATE VIRTUAL TABLE mxl_text_fts USING fts5(
    text, content='mxl_text', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER mxl_text_ai AFTER INSERT ON mxl_text BEGIN
    INSERT INTO mxl_text_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER mxl_text_ad AFTER DELETE ON mxl_text BEGIN
    INSERT INTO mxl_text_fts(mxl_text_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER mxl_text_au AFTER UPDATE ON mxl_text BEGIN
    INSERT INTO mxl_text_fts(mxl_text_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO mxl_text_fts(rowid, text) VALUES (new.id, new.text);
END;
"""

INSERT_SQL = {
    'mxl_documents': 'INSERT INTO mxl_documents'
                     ' (object_id, source_format, schema_version, sha256, structure_sha256,'
                     ' height, column_count, document_json, original, error)'
                     ' VALUES (?,?,?,?,?,?,?,?,?,?)',
    'mxl_areas': 'INSERT INTO mxl_areas'
                 ' (document_id, name, kind, begin_row, end_row, begin_col, end_col, column_set)'
                 ' VALUES (?,?,?,?,?,?,?,?)',
    'mxl_parameters': 'INSERT INTO mxl_parameters'
                      ' (document_id, name, kind, row_index, col_index, column_set)'
                      ' VALUES (?,?,?,?,?,?)',
    'mxl_area_parameters': 'INSERT OR IGNORE INTO mxl_area_parameters'
                           ' (area_id, parameter_id) VALUES (?,?)',
    'mxl_resources': 'INSERT INTO mxl_resources'
                     ' (document_id, sha256, data, ref) VALUES (?,?,?,?)',
    'mxl_text': 'INSERT INTO mxl_text'
                ' (document_id, row_index, col_index, language, kind, text) VALUES (?,?,?,?,?,?)',
}


def insert_document(conn, object_id, raw, stats):
    """Индексируем разобранную модель. Ошибки SQLite прерывают всю транзакцию."""
    fmt = 'xml' if raw.lstrip(b'\xef\xbb\xbf \t\r\n').startswith(b'<') else 'mxl'
    blobs = {}
    try:
        doc = _mxl.read_bytes(raw)
        spec = _mxl.project_document(doc, resources=blobs)
        data = json.dumps(spec, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        text_rows = list(_mxl.text_items(doc))
    except (ValueError, TypeError, IndexError, KeyError, AttributeError,
            OverflowError, RecursionError) as exc:
        # Не теряем исходник и не оставляем полузаполненный поисковый индекс.
        conn.execute(INSERT_SQL['mxl_documents'], (
            object_id, fmt, _mxl.VERSION, _mxl.sha256(raw), None, None, None, None,
            raw, f'{type(exc).__name__}: {exc}'[:1000]))
        stats['mxl_failed'] = stats.get('mxl_failed', 0) + 1
        return
    meta = spec['metadata']
    did = conn.execute(INSERT_SQL['mxl_documents'], (
        object_id, fmt, _mxl.VERSION, meta['sourceSha256'], meta['structureSha256'],
        doc.height, doc.max_col() + 1, data, raw, None)).lastrowid
    area_ids = {}
    for item in doc.named_items:
        a = item.area
        if a is None:
            continue
        aid = conn.execute(INSERT_SQL['mxl_areas'], (
            did, item.name, a.type, a.begin_row, a.end_row,
            a.begin_column, a.end_column, a.columns_id)).lastrowid
        area_ids.setdefault(item.name, []).append(aid)
    links = []
    for name, cells in spec['analysis']['parameterMap'].items():
        for cell in cells:
            pid = conn.execute(INSERT_SQL['mxl_parameters'], (
                did, name, cell['kind'], cell['row'], cell['col'], cell.get('columnSet'))).lastrowid
            links.extend((aid, pid) for area in cell['areas'] for aid in area_ids[area])
    conn.executemany(INSERT_SQL['mxl_area_parameters'], links)
    conn.executemany(INSERT_SQL['mxl_resources'],
                     ((did, key, blob, None) for key, blob in blobs.items()))
    conn.executemany(INSERT_SQL['mxl_resources'],
                     ((did, None, None, p.ref) for p in doc.pictures if p.ref))
    conn.executemany(INSERT_SQL['mxl_text'], ((did,) + row for row in text_rows))
    stats['mxl'] = stats.get('mxl', 0) + 1


def from_dump(conn, object_id, ext, declared, stats):
    """Отличаем табличный документ от СКД, оформления и прочих Template.*."""
    for name in ('Template.xml', 'Template.mxl', 'Template.bin'):
        path = os.path.join(ext, name)
        if not os.path.isfile(path):
            continue
        with open(path, 'rb') as stream:
            head = stream.read(4096)
            if (not head.startswith(b'MOXCEL') and
                    b'http://v8.1c.ru/8.2/data/spreadsheet' not in head and
                    not (declared and name != 'Template.bin')):
                continue
            raw = head + stream.read()
        insert_document(conn, object_id, raw, stats)
        return True
    return False
