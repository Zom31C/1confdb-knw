"""Чтение макета из БД. Экспортная часть bsl-trans-form 0.2.0, без сборщика форм."""

from .exporter import xml_to_bsl
from .xmlio import FormError


def read_form_bsl(conn, path, *, full=False, native_options=None):
    """Вернуть (процедура, источник) по внутреннему пути из meta_object.

    По умолчанию работаем только с содержимым базы. Для чтения исходного
    двоичного файла CLI передаёт native_options. MCP не запускает процессы.
    """
    row = conn.execute(
        "SELECT id, type, parent_id FROM meta_object WHERE path=?", (path,)
    ).fetchone()
    if not row:
        raise FormError(f"Форма не найдена: {path}")
    oid, typ, parent_id = row
    if not (typ or "").endswith("Form"):
        raise FormError(f"Укажите путь самой формы, получен объект {path}")
    layout = conn.execute(
        "SELECT path, data FROM file WHERE object_id=? AND data IS NOT NULL "
        "AND (path LIKE '%/Form.xml' OR path='Form.xml' OR path LIKE '%.elem.json') "
        "ORDER BY path LIKE '%.elem.json', id LIMIT 1",
        (oid,),
    ).fetchone()
    filename, data = layout or ("", None)
    try:
        if filename.lower().endswith(".xml"):
            return xml_to_bsl(data, code_only=not full), "Form.xml"
        if full:
            if native_options is not None:
                from .full import original_xml

                xml = original_xml(conn, oid, path, **native_options)
                return xml_to_bsl(xml), "Form.xml"
            raise FormError(
                "В базе нет полного Form.xml. Добавьте его командой "
                "confdb extract Файл --db База --full-forms или используйте базу из XML-выгрузки."
            )
        if not layout:
            raise FormError(f"Макет формы не сохранён в базе: {path}")
        from .cf import render_cf

        return render_cf(conn, oid, parent_id, data), "elem.json"
    except FormError:
        raise
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        RecursionError,
    ) as exc:
        raise FormError(f"Не удалось прочитать макет {filename}: {exc}") from exc


__all__ = ["FormError", "read_form_bsl", "xml_to_bsl"]
