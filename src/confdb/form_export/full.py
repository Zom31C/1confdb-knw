"""Полные формы двоичных источников. Внешнюю утилиту запускает только CLI."""

import json
import sqlite3
from pathlib import Path

from ..extract import file_sha256
from .native import BINARY, binary_form_xml, export_layouts
from .xmlio import FormError


def _source(conn, source_id, override):
    row = conn.execute(
        "SELECT file, file_sha256 FROM source WHERE id=?", (source_id,)
    ).fetchone()
    if not row or not row[1]:
        raise FormError(
            "Нет SHA-256 исходника. Для --full нужна база с отпечатком файла "
            "или база из XML-выгрузки."
        )
    source = Path(override or row[0] or "")
    if source.suffix.lower() not in BINARY or not source.is_file():
        raise FormError(
            "В базе нет Form.xml и недоступен исходный двоичный файл. "
            "Укажите его через --source либо используйте базу из XML-выгрузки."
        )
    if file_sha256(str(source)) != row[1]:
        raise FormError(
            "SHA-256 файла отличается от источника базы. Проверьте релиз или обновите базу."
        )
    return source.resolve(), row[1]


def _unchanged(source, sha):
    if file_sha256(str(source)) != sha:
        raise FormError(
            "Во время выгрузки исходный файл изменился. Повторите после обновления базы."
        )


def original_xml(conn, oid, path, *, source=None, ibcmd=None, temp_dir=None):
    source_id, uid = conn.execute(
        "SELECT source_id, uuid FROM meta_object WHERE id=?", (oid,)
    ).fetchone()
    if not uid:
        raise FormError(f"В базе нет UUID формы {path}")
    binary, sha = _source(conn, source_id, source)
    data = binary_form_xml(binary, path, uuid=uid, ibcmd=ibcmd, temp_dir=temp_dir)
    _unchanged(binary, sha)
    return data


def store_layouts(db, source, *, ibcmd=None, temp_dir=None):
    """Дополнить собранную базу с проверкой покрытия всех управляемых форм."""
    conn = sqlite3.connect(
        Path(db).resolve().as_uri() + "?mode=rw", uri=True, timeout=60
    )
    try:
        row = conn.execute("SELECT id FROM source ORDER BY id LIMIT 1").fetchone()
        if not row:
            raise FormError("База не содержит сведений об источнике")
        source_id = row[0]
        binary, sha = _source(conn, source_id, source)
        with export_layouts(binary, ibcmd=ibcmd, temp_dir=temp_dir) as layouts:
            _unchanged(binary, sha)
            # Экспорт не блокирует обновления. Перед заменой проверяем версию ещё раз.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    "SELECT 1 FROM source WHERE id=? AND file_sha256=?",
                    (source_id, sha),
                ).fetchone():
                    raise FormError("Во время выгрузки база была обновлена")
                conn.execute(
                    "DELETE FROM file WHERE source_id=? AND kind='form-xml'",
                    (source_id,),
                )
                seen = set()
                managed = {
                    uid.lower(): path
                    for uid, path, header in conn.execute(
                        "SELECT uuid, path, header_json FROM meta_object "
                        "WHERE source_id=? AND type LIKE '%Form'",
                        (source_id,),
                    )
                    if uid and str(json.loads(header or "{}").get("Тип формы")) == "1"
                }
                for key in layouts.keys:
                    uid = layouts.uuid(key)
                    found = conn.execute(
                        "SELECT id, path FROM meta_object WHERE uuid=? AND source_id=? "
                        "AND type LIKE '%Form'",
                        (uid, source_id),
                    ).fetchall()
                    if uid in seen or len(found) != 1:
                        raise FormError(
                            f"Нельзя однозначно связать форму {key} с UUID {uid} в базе"
                        )
                    oid, path = found[0]
                    seen.add(uid)
                    data = layouts.read(key)
                    conn.execute(
                        "INSERT INTO file(source_id,object_id,path,kind,size,data) "
                        "VALUES(?,?,?,'form-xml',?,?)",
                        (source_id, oid, path + "/Ext/Form.xml", len(data), data),
                    )
                missing = managed.keys() - seen
                if missing:
                    example = managed[min(missing)]
                    raise FormError(
                        f"Выгрузка неполна. Отсутствует форм: {len(missing)}, включая {example}"
                    )
                return len(seen)
    finally:
        conn.close()
