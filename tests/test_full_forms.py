"""Полный экспорт. Имитируем только запуск ibcmd, читаем настоящие ZIP и SQLite."""

import hashlib
import sqlite3
import zipfile

import pytest
from test_parity import FORM_UUID, make_cf_tree

from confdb.__main__ import main
from confdb.cf_update import update_cf_tree
from confdb.db.writer import write_db
from confdb.form_export import FormError, native, read_form_bsl
from confdb.form_export.full import store_layouts
from confdb.mcp_server import McpServer

PATH = "Catalog/Справочник1/CatalogForm/ФормаЭлемента"
RU = "Справочник.Справочник1.ФормаЭлемента"
STEM = "Catalogs/Справочник1/Forms/ФормаЭлемента"
XML = """<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" version="2.20">
<AutoCommandBar name="ФормаКоманднаяПанель" id="-1"/>
<ChildItems><CheckBoxField name="ПолноеПоле" id="52"><Visible>true</Visible>
<DataPath>Объект.Готов</DataPath><Unmapped><Nested flag="1"/></Unmapped>
</CheckBoxField></ChildItems></Form>""".encode()


@pytest.fixture
def binary(tmp_path, monkeypatch):
    cfg = tmp_path / "исходный файл.cfe"
    cfg.write_bytes(b"fixture")
    exe = tmp_path / "ibcmd.exe"
    exe.touch()
    monkeypatch.setenv("IBCMD", str(exe))
    tree = tmp_path / "tree"
    tree.mkdir()
    make_cf_tree(str(tree))
    db = tmp_path / "base.db"
    write_db(
        str(tree),
        str(db),
        source_file=str(cfg),
        source_sha256=hashlib.sha256(cfg.read_bytes()).hexdigest(),
        build_fts=False,
    )
    calls = []
    entries = {STEM: (FORM_UUID, XML)}

    def fake_run(executable, work, *args):
        assert executable == exe
        calls.append(args)
        if args[:2] == ("config", "export"):
            with zipfile.ZipFile(args[-1], "w") as z:
                for stem, (uid, xml) in entries.items():
                    z.writestr(
                        stem + ".xml",
                        f'<MetaDataObject><Form uuid="{uid}"/></MetaDataObject>',
                    )
                    z.writestr(stem + "/Ext/Form.xml", xml)

    monkeypatch.setattr(native, "_run", fake_run)
    return cfg, db, tree, calls, entries


def test_full_cli_from_db_and_file(binary, tmp_path, capsys):
    cfg, db, _, calls, _ = binary
    with sqlite3.connect(db) as conn, pytest.raises(FormError, match="--full-forms"):
        read_form_bsl(conn, PATH, full=True)
    assert not calls
    a, b = tmp_path / "a.bsl", tmp_path / "b.bsl"
    assert main(["form-bsl", str(db), RU, "--full", "-o", str(a)]) == 0
    assert main(["form-bsl", str(cfg), PATH, "--full", "-o", str(b)]) == 0
    assert a.read_bytes() == b.read_bytes()
    text = a.read_text(encoding="utf-8-sig")
    assert "@id 52" in text and "Unmapped" in text and ".Видимость" not in text
    assert len(calls) == 4
    other = tmp_path / "copy.cfe"
    cfg.rename(other)
    assert main(["form-bsl", str(db), RU, "--full", "--source", str(other)]) == 0
    other.write_bytes(b"other")
    out = tmp_path / "bad.bsl"
    assert (
        main(
            ["form-bsl", str(db), RU, "--full", "--source", str(other), "-o", str(out)]
        )
        == 1
    )
    assert not out.exists() and "SHA-256" in capsys.readouterr().err
    assert len(calls) == 6


def test_offline_mcp_and_update(binary, tmp_path):
    cfg, db, tree, calls, entries = binary
    server = McpServer([str(db)])
    try:
        assert "elem.json" in server.form_bsl(RU)

        def request():
            return server.handle(
                {
                    "id": 1,
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {
                        "name": "form_bsl",
                        "arguments": {"path": RU, "full": True},
                    },
                }
            )["result"]

        assert request()["isError"] and not calls
        assert (
            main(
                ["extract", str(cfg), "--db", str(db), "--full-forms", "--workers", "1"]
            )
            == 0
        )
        assert len(calls) == 2
        # Повторное сохранение идемпотентно, ошибка середины загрузки откатывает замену.
        assert store_layouts(db, cfg) == 1
        entries["CommonForms/Чужая"] = ("other", XML)
        with pytest.raises(FormError, match="UUID"):
            store_layouts(db, cfg)
        assert len(calls) == 6
        with sqlite3.connect(db) as conn:
            assert conn.execute(
                "SELECT data FROM file WHERE kind='form-xml'"
            ).fetchall() == [(XML,)]
        cfg.unlink()
        assert "ПолноеПоле" in server.form_bsl(RU) and "@id" not in server.form_bsl(RU)
        assert "Unmapped" in request()["content"][0]["text"]
        out = tmp_path / "offline.bsl"
        assert main(["form-bsl", str(db), RU, "--full", "-o", str(out)]) == 0
        assert "@id 52" in out.read_text(encoding="utf-8-sig") and len(calls) == 6
        update_cf_tree(
            str(tree),
            str(db),
            source_file=str(cfg),
            source_sha256="changed",
            rebuild_fts=False,
        )
        assert request()["isError"] and "elem.json" in server.form_bsl(RU)
    finally:
        server.close_all()
