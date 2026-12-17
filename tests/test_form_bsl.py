"""Макеты управляемых форм из обеих разновидностей базы знаний."""

import json
import sqlite3

import pytest
from test_parity import make_cf_tree, make_xml_dump

from confdb.__main__ import main
from confdb.bsl_syntax import check_text
from confdb.db.writer import write_db
from confdb.dump.build import build_db
from confdb.form_export import FormError, read_form_bsl
from confdb.mcp_server import McpServer

PATH = "Catalog/Справочник1/CatalogForm/ФормаЭлемента"
RU = "Справочник.Справочник1.ФормаЭлемента"


def _request(server, **args):
    return server.handle(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "form_bsl", "arguments": args},
        }
    )["result"]


@pytest.fixture
def layouts(tmp_path):
    cf = tmp_path / "cf"
    xml = tmp_path / "xml"
    cf.mkdir()
    xml.mkdir()
    make_cf_tree(str(cf))
    make_xml_dump(str(xml))
    cf_db, xml_db = str(tmp_path / "cf.db"), str(tmp_path / "xml.db")
    write_db(str(cf), cf_db, source_file="test.cf", build_fts=False)
    build_db(str(xml), xml_db, workers=1, build_fts=False, log=lambda *a: None)
    return cf_db, xml_db


def test_xml_and_cf_mcp(layouts):
    server = McpServer(list(layouts))
    try:
        for db in ("xml", "cf"):
            result = _request(server, path=RU, db=db)
            text = result["content"][0]["text"]
            assert not result.get("isError"), text
            assert "Процедура СоздатьФорму(Форма)" in text
            assert 'Новый РеквизитФормы("Объект"' in text
            assert "СправочникОбъект.Справочник1" in text
            assert 'Команды.Добавить("Команда1")' in text
            assert 'Параметры.Добавить("Параметр1"' in text
            assert "КонецПроцедуры" in text
            assert ("elem.json" in text) == (db == "cf")
            assert text.count("elem.json") <= 1
            assert "@data" not in text
            assert "form_bsl" in server.object_card(RU, db=db, sections="forms")
        group = _request(server, path=PATH, db="*")["content"][0]["text"]
        assert "Form.xml" in group and "elem.json" in group
        short = server.form_bsl(RU, db="xml", limit=2)
        assert "offset=2" in short and "Новый РеквизитФормы" not in short
        assert "Новый РеквизитФормы" in server.form_bsl(PATH, db="xml", offset=2)
        assert _request(server, db="xml", path="Справочник.Справочник1")["isError"]
        assert _request(server, db="xml", path="ОбщаяФорма.Нету")["isError"]
    finally:
        server.close_all()


def test_xml_cli(layouts, tmp_path, capsys):
    cf_db, xml_db = layouts
    target = tmp_path / "Новая папка" / "Макет.bsl"
    cmd = ["form-bsl", xml_db, RU, "--full", "-o", str(target)]
    assert main(cmd) == 0
    code = target.read_text(encoding="utf-8-sig")
    assert "@id 1" in code and "@data" in code
    assert not check_text(code)
    assert main(cmd) == 1
    assert target.read_text(encoding="utf-8-sig") == code
    assert main(["form-bsl", cf_db, RU, "--full"]) == 1
    assert "XML-выгрузки" in capsys.readouterr().err
    assert main(["form-bsl", xml_db, RU]) == 0
    compact = capsys.readouterr().out
    assert "СоздатьФорму" in compact and "@data" not in compact


def test_controls_and_live_change(layouts):
    _, xml_db = layouts
    server = McpServer([xml_db])
    conn = sqlite3.connect(xml_db)
    try:
        old = server.form_bsl(RU)
        layout = """<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" version="2.20">
        <ChildItems><UsualGroup name="Шапка" id="1">
          <Visible>true</Visible><ChildItems><CheckBoxField name="Готов" id="2">
          <DataPath>Объект.Готов</DataPath><Events>
          <Event name="OnChange">ИзменилиФлажок</Event></Events></CheckBoxField>
          </ChildItems></UsualGroup></ChildItems></Form>"""
        with conn:
            conn.execute(
                "UPDATE file SET data=? WHERE path LIKE '%/Form.xml'",
                (layout.encode(),),
            )
        new = server.form_bsl(RU)
        assert new != old and "Объект.Готов" in new
        assert "ВидПоляФормы.ПолеФлажка" in new
        assert 'Тип("ПолеФормы"), ГруппаШапка' in new
        assert 'УстановитьДействие("ПриИзменении", "ИзменилиФлажок")' in new
        assert ".Видимость" not in new
        for data in (b"<Form>", None):
            with conn:
                conn.execute(
                    "UPDATE file SET data=? WHERE path LIKE '%/Form.xml'", (data,)
                )
            assert _request(server, path=RU)["isError"]
    finally:
        conn.close()
        server.close_all()


def test_cf_tree_links_and_handlers(layouts):
    cf_db, _ = layouts
    conn = sqlite3.connect(cf_db)
    try:
        fid, source = conn.execute(
            "SELECT id,data FROM file WHERE path LIKE '%.elem.json'"
        ).fetchone()
        elem = json.loads(source)
        button = [
            "14",
            ["4"],
            "0",
            "0",
            "0",
            '"Выгрузить"',
            ["1", "0"],
            ["1", "0"],
            ["0"],
        ]
        panel = [
            "22",
            ["3", "02023637-7868-4a5f-8576-835a76e0c9ba"],
            "0",
            "0",
            "0",
            "9",
            '"СтрокиКоманднаяПанель"',
        ] + ["0"] * 14
        panel.extend(["1", "a9f3b1ac-f51b-431e-b102-55a69acdecad", button])
        elem["tree"] = [
            {
                "type": "Group",
                "name": "Лист",
                "child": [
                    {"name": "Код", "type": "Field"},
                    {"name": "Пуск", "type": "Button"},
                ],
            }
        ]
        elem["data"] = {
            "Лист": {"raw": ["22", ["1"], "0", "0", "0", "4", '"Лист"']},
            "Лист/Код": {
                "raw": [
                    "37",
                    ["2"],
                    "0",
                    "0",
                    "0",
                    "2",
                    '"Код"',
                    "1",
                    "0",
                    ["1", "1", ['"ru"', '"Код клиента"']],
                    ["1", "0"],
                    ["2", ["1"], ["-2"]],
                    [
                        "32",
                        ["3", "0"],
                        "0",
                        ["1", "1960479b-4d89-4eba-8b39-0aa802020558", '"ВыборКода"'],
                    ],
                    ["1", "fe115cc8-9e33-4684-a166-bd5136fe7a9f", '"ОбновитьКод"'],
                ]
            },
            "Лист/Пуск": {"ИмяКоманды": "Команда1"},
        }
        elem["tree"].append({"type": "Table", "name": "Строки"})
        elem["data"]["Строки"] = {
            "raw": ["55", ["2"], "0", "0", "0", '"Строки"', panel]
        }
        with conn:
            conn.execute(
                "UPDATE file SET data=? WHERE id=?", (json.dumps(elem).encode(), fid)
            )
        code, source = read_form_bsl(conn, PATH)
        assert source == "elem.json" and "Частичное" in code
        assert not check_text(code)
        assert ".Вид = ВидГруппыФормы.Страница;" in code
        assert "Объект.Code" in code and "Код клиента" in code
        assert 'УстановитьДействие("ПриИзменении", "ОбновитьКод")' in code
        assert 'УстановитьДействие("НачалоВыбора", "ВыборКода")' in code
        assert 'ИмяКоманды = "Команда1"' in code
        assert "ТаблицаСтроки.КоманднаяПанель" in code
        assert (
            'Добавить("Выгрузить", Тип("КнопкаФормы"), КоманднаяПанельСтроки)' in code
        )
        header = ["49"] + ["0"] * 9 + [["1", "1", ['"ru"', '"Мои обсуждения"']]]
        header.append(["1", "79cea13e-f6fb-4483-905d-713326405771", '"Загрузка"'])
        with conn:
            conn.execute(
                "UPDATE file SET data=? WHERE id=?", (b'{"tree":[],"data":{}}', fid)
            )
            conn.execute(
                "UPDATE meta_object SET header_json=? WHERE path=?",
                (json.dumps({"form": [[["0", header]]]}), PATH),
            )
        code, _ = read_form_bsl(conn, PATH)
        assert "Мои обсуждения" in code and "АвтоЗаголовок = Ложь" in code
        assert (
            'УстановитьДействие("ПриЗагрузкеДанныхИзНастроекНаСервере", "Загрузка")'
            in code
        )
        for payload in (b"{", b"{}", b'{"tree":[null]}'):
            with conn:
                conn.execute("UPDATE file SET data=? WHERE id=?", (payload, fid))
            with pytest.raises(FormError):
                read_form_bsl(conn, PATH)
        with conn:
            conn.execute(
                "UPDATE meta_object SET header_json=? WHERE path=?",
                (json.dumps({"Тип формы": "0"}), PATH),
            )
        with pytest.raises(FormError, match="Обычные формы"):
            read_form_bsl(conn, PATH)
    finally:
        conn.close()
