"""Проверки целостности распаковки и повторного запуска извлечения."""
import io
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from confdb.cf_update import update_cf
from confdb.db.writer import write_db
from confdb.extract import check_same_source, extract, file_sha256, source_info
from confdb.v8 import decoder, helper
from confdb.v8.container import inflate, validate_file_name
from confdb.v8.container_doc import Block, Document
from test_writer import make_dump


def test_inflate_requires_end_of_stream():
    raw = b'abcdef' * 400_000
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(raw) + compressor.flush()
    dest = io.BytesIO()
    inflate([compressed[:1], compressed[1:]], dest)
    assert dest.getvalue() == raw
    with pytest.raises(ValueError, match='Неполный поток DEFLATE'):
        inflate([compressed[:-1]], io.BytesIO())


def test_document_requires_declared_data():
    data = b'doc'
    container = SimpleNamespace(offset=0, block_header_size=0, file_size=len(data), end_marker=100)
    document = Document(container)
    with pytest.raises(ValueError, match='Неполный блок данных'):
        list(document.read_chunk(io.BytesIO(data), 0, Block(4, 4, container.end_marker)))
    with pytest.raises(ValueError, match='не хватает 1 байт'):
        list(document.read_chunk(io.BytesIO(data), 0, Block(4, 3, container.end_marker)))


def test_container_uses_flat_windows_file_names():
    validate_file_name('d0814449-5b74-4f52-ab38-0ac7265db622.0')
    with pytest.raises(ValueError, match='Недопустимое имя файла'):
        validate_file_name('NUL')


def test_partial_database_retries_the_same_source(tmp_path, monkeypatch):
    src = tmp_path / 'source.cf'
    src.write_bytes(b'configuration')
    db = tmp_path / 'base.sqlite'
    dump = tmp_path / 'dump'
    make_dump(str(dump))
    sha = file_sha256(src)
    write_db(dump, db, source_file=str(src), source_sha256=sha, build_fts=False,
             skipped_objects=2)
    assert source_info(db)['skipped_objects'] == 2
    assert check_same_source(src, db) == (sha, False)

    received = []
    monkeypatch.setattr('confdb.extract.extract',
                        lambda *args, **kwargs: received.append((args, kwargs)))
    update_cf(src, db, rebuild_fts=False)
    assert len(received) == 1


def test_reused_temp_parent_keeps_runs_isolated(tmp_path, monkeypatch):
    src = tmp_path / 'source.cf'
    src.write_bytes(b'configuration')
    parent = tmp_path / 'work'
    entries = iter(('first', 'second'))
    payloads = []

    def stage1(_source, work, *, keep_raw):
        assert keep_raw
        stage = Path(work) / 'decode_stage_1'
        (stage / '0').mkdir(parents=True)
        return str(stage)

    class Handler:
        def decode(self, src_dir, dest_dir):
            helper.bin_write(b'data', dest_dir, next(entries))
            return []

    def record_payload(*args, virtual_tree, **kwargs):
        payloads.append(set(virtual_tree))
        return {}

    monkeypatch.setattr('confdb.extract.unpack_stage1', stage1)
    monkeypatch.setattr(decoder.Decoder, 'detect_version', lambda *a, **k: Handler())
    monkeypatch.setattr('confdb.db.writer.write_db', record_payload)
    first = extract(src, db_path=tmp_path / 'first.db', temp_dir=parent, keep_temp=True)
    second = extract(src, db_path=tmp_path / 'second.db', temp_dir=parent, keep_temp=True)
    assert payloads == [{'first'}, {'second'}]
    assert first['temp_dir'] != second['temp_dir']
    assert set(parent.iterdir()) == {Path(first['temp_dir']), Path(second['temp_dir'])}


def test_stream_failure_restores_disk_writes(tmp_path, monkeypatch):
    src = tmp_path / 'stage1'
    (src / '0').mkdir(parents=True)
    dest = tmp_path / 'stage3'

    class Handler:
        def decode(self, src_dir, dest_dir):
            if helper.stream_active():
                raise OSError('ошибка декодирования')
            helper.bin_write(b'ok', dest_dir, 'result')
            return []

    monkeypatch.setattr(decoder.Decoder, 'detect_version', lambda *a, **k: Handler())
    with pytest.raises(OSError, match='ошибка декодирования'):
        decoder.decode(src, dest, options={'stream_root': dest, 'stream_sink': tmp_path / 'payload'})
    decoder.decode(src, dest)
    assert (dest / 'result').read_bytes() == b'ok'
