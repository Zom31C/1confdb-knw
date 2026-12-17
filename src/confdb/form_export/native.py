"""Получение исходного Ext/Form.xml через штатную выгрузку 1С в ZIP.

Отдельная временная файловая база нужна ibcmd даже при экспорте с --file.
Пользовательские базы не открываются, файлы из архива не распаковываются.
"""

import os
import shutil
import subprocess
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .xmlio import FormError, parse, read_form

BINARY = (".cf", ".cfe", ".epf", ".erf")
_OWNERS = {
    "AccountingRegisters": ("AccountingRegister", "РегистрБухгалтерии"),
    "AccumulationRegisters": ("AccumulationRegister", "РегистрНакопления"),
    "BusinessProcesses": ("BusinessProcess", "БизнесПроцесс"),
    "CalculationRegisters": ("CalculationRegister", "РегистрРасчета"),
    "Catalogs": ("Catalog", "Справочник"),
    "ChartsOfAccounts": ("ChartOfAccounts", "ПланСчетов"),
    "ChartsOfCalculationTypes": ("ChartOfCalculationTypes", "ПланВидовРасчета"),
    "ChartsOfCharacteristicTypes": ("ChartOfCharacteristicType", "ПланВидовХарактеристик"),
    "DataProcessors": ("DataProcessor", "Обработка"),
    "DocumentJournals": ("DocumentJournal", "ЖурналДокументов"),
    "Documents": ("Document", "Документ"),
    "Enums": ("Enum", "Перечисление"),
    "ExchangePlans": ("ExchangePlan", "ПланОбмена"),
    "FilterCriteria": ("FilterCriterion", "КритерийОтбора"),
    "InformationRegisters": ("InformationRegister", "РегистрСведений"),
    "Reports": ("Report", "Отчет"),
    "SettingsStorages": ("SettingsStorage", "ХранилищеНастроек"),
    "Tasks": ("Task", "Задача"),
}


def resolve_ibcmd(explicit=None):
    """Предпочитаем явно выбранную платформу, затем последнюю установленную."""
    selected = explicit or os.environ.get("IBCMD")
    if selected:
        path = Path(selected).expanduser()
        if path.is_file():
            return path.resolve()
        raise FormError(f"Не найден ibcmd по указанному пути {path}")
    installed = []
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if not os.environ.get(key):
            continue
        for path in (Path(os.environ[key]) / "1cv8").glob("*/bin/ibcmd.exe"):
            parts = path.parents[1].name.split(".")
            if all(p.isdecimal() for p in parts) and path.is_file():
                installed.append((tuple(map(int, parts)), path))
    if installed:
        return max(installed, key=lambda x: x[0])[1]
    command = shutil.which("ibcmd")
    if command:
        return Path(command).resolve()
    raise FormError(
        "Для полного экспорта из двоичного файла нужна утилита 1С ibcmd. "
        "Укажите путь через --ibcmd или переменную IBCMD."
    )


def _run(executable, work, *args):
    try:
        result = subprocess.run(
            [str(executable), *args],
            cwd=work,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=3600,
        )
    except subprocess.TimeoutExpired as exc:
        raise FormError("Выгрузка 1С превысила час ожидания") from exc
    except OSError as exc:
        raise FormError(f"Не удалось запустить {executable} — {exc}") from exc
    if result.returncode:
        message = result.stdout.decode("utf-8-sig", errors="replace").strip()
        raise FormError(f"ibcmd завершился с кодом {result.returncode}. {message[-2000:]}")


def _paths(key):
    """Уникальный путь 1С и допустимые короткие обозначения одной формы."""
    stem = key[: -len("/Ext/Form.xml")]
    parts = stem.split("/")
    name = parts[-1]
    paths = [stem, name]
    if len(parts) == 2 and parts[0] in ("Forms", "CommonForms"):
        kind, ru = ("Form", "Форма") if parts[0] == "Forms" else ("CommonForm", "ОбщаяФорма")
        paths = [f"{ru}.{name}", f"{kind}/{name}", *paths]
    elif len(parts) == 4 and parts[2] == "Forms" and parts[0] in _OWNERS:
        owner = parts[1]
        kind, ru = _OWNERS[parts[0]]
        child = "Form" if kind == "DataProcessor" else kind + "Form"
        paths = [
            f"{ru}.{owner}.{name}",
            f"{ru}.{owner}.Форма.{name}",
            f"{kind}/{owner}/{child}/{name}",
            f"{kind}.{owner}.Form.{name}",
            *paths,
        ]
    return paths


def _normalized(value):
    return value.casefold().replace("ё", "е").replace(" ", "").replace("-", "")


def _choose(keys, path):
    if not keys:
        raise FormError("В файле нет управляемых форм с Ext/Form.xml")
    target = _normalized(path) if path else None
    matches = [k for k in keys if not target or any(_normalized(p) == target for p in _paths(k))]
    if len(matches) != 1:
        choices = matches or keys
        names = ", ".join(_paths(k)[0] for k in choices[:12])
        reason = "Неоднозначный выбор формы" if matches else f"Форма {path} не найдена"
        raise FormError(f"{reason}. Укажите полный путь формы. Доступны {names}")
    return matches[0]


class Layouts:
    """Каталог форм одной штатной выгрузки. При поиске в БД сверяем UUID."""

    def __init__(self, archives):
        self.files = {}
        for archive in archives:
            for name in archive.namelist():
                if not name.endswith("/Ext/Form.xml"):
                    continue
                parts = name.split("/")
                if len(parts) < 4 or parts[-4] not in ("Forms", "CommonForms"):
                    continue
                if name in self.files:
                    raise FormError("Выгрузка содержит дублирующиеся пути форм")
                self.files[name] = archive
        self.keys = sorted(self.files)

    def uuid(self, key):
        header = key[: -len("/Ext/Form.xml")] + ".xml"
        try:
            root = parse(self.files[key].read(header))
        except KeyError as exc:
            raise FormError(f"Нет описания формы {header}") from exc
        if not len(root) or not root[0].get("uuid"):
            raise FormError(f"В {header} отсутствует UUID формы")
        return root[0].get("uuid").lower()

    def read(self, key):
        data = self.files[key].read(key)
        read_form(data)
        return data

    def select(self, path=None, *, uuid=None):
        if not self.keys:
            raise FormError("В файле нет управляемых форм с Ext/Form.xml")
        keys = self.keys
        if uuid:
            # Приоритет идентификатора важен при переименованиях и снятии префикса.
            expected = uuid.lower()
            exact = [k for k in keys if path and path in _paths(k)]
            if len(exact) == 1 and self.uuid(exact[0]) == expected:
                return self.read(exact[0])
            keys = [k for k in keys if self.uuid(k) == expected]
            if len(keys) != 1:
                raise FormError(
                    f"В выгрузке нет единственной управляемой формы {path} с UUID {uuid}"
                )
            return self.read(keys[0])
        return self.read(_choose(keys, path))


def _cf_names(info, selection):
    """Достаём настоящие имена объектов, в том числе у форм со снятым префиксом."""
    owners = {v[0]: k for k, v in _OWNERS.items()}
    owners["ChartOfCharacteristicTypes"] = "ChartsOfCharacteristicTypes"
    forms = {}
    for node in parse(info).iter("Metadata"):
        name = node.get("name", "")
        parts = name.split(".")
        if len(parts) == 2 and parts[0] == "CommonForm":
            stem = "CommonForms/" + parts[1]
        elif len(parts) == 4 and parts[2] == "Form":
            stem = f"{owners.get(parts[0], parts[0])}/{parts[1]}/Forms/{parts[3]}"
        else:
            continue
        forms[stem + "/Ext/Form.xml"] = (name, node.get("id", "").lower())
    if selection is None:
        return [v[0] for v in forms.values()]
    path, uid = selection
    if uid:
        matches = [name for name, value in forms.values() if value == uid.lower()]
        if len(matches) != 1:
            raise FormError(f"Форма {path} с UUID {uid} не найдена в исходной конфигурации")
        return matches
    return [forms[_choose(sorted(forms), path)][0]]


def _batches(names):
    # Оставляем запас до ограничения длины командной строки Windows.
    group, size = [], 0
    for name in names:
        if group and size + len(name) > 26000:
            yield group
            group, size = [], 0
        group.append(name)
        size += len(name) + 1
    if group:
        yield group


def _archives(executable, work, source, selection):
    data = f"--data={work / 'data'}"
    create = ["infobase", "create", data, "--create-database"]
    # В большой CF полный ZIP может оборваться на ресурсах и правах ролей.
    # Выгружаем только выбранные формы из одноразовой базы без применения конфигурации.
    if source.suffix.lower() == ".cf" and source.stat().st_size >= 32 * 1024**2:
        _run(executable, work, *create, f"--load={source}")
        _run(executable, work, "config", "export", "info", data, f"--out={work}")
        names = _cf_names((work / "ConfigDumpInfo.xml").read_bytes(), selection)
        for i, batch in enumerate(_batches(names)):
            archive = work / f"forms-{i}.zip"
            _run(
                executable,
                work,
                "config",
                "export",
                "objects",
                data,
                f"--out={archive}",
                "--archive",
                "--recursive",
                "--threads=4",
                *batch,
            )
            yield archive
    else:
        archive = work / "dump.zip"
        _run(executable, work, *create)
        _run(
            executable,
            work,
            "config",
            "export",
            data,
            f"--file={source}",
            "--threads=4",
            "--archive",
            str(archive),
        )
        yield archive


@contextmanager
def export_layouts(source, *, ibcmd=None, temp_dir=None, selection=None):
    """Штатная выгрузка из двоичного файла. Действует только внутри with."""
    source = Path(source).resolve()
    if source.suffix.lower() not in BINARY or not source.is_file():
        raise FormError(f"Ожидается существующий файл .cf, .cfe, .epf или .erf — {source}")
    executable = resolve_ibcmd(ibcmd)
    with tempfile.TemporaryDirectory(prefix="btf_", dir=temp_dir) as folder:
        work = Path(folder).resolve()
        try:
            with ExitStack() as stack:
                dumps = []
                for archive in _archives(executable, work, source, selection):
                    if not archive.is_file():
                        raise FormError("ibcmd не создал архив выгрузки")
                    dumps.append(stack.enter_context(zipfile.ZipFile(archive)))
                yield Layouts(dumps)
        except (zipfile.BadZipFile, NotImplementedError) as exc:
            raise FormError(f"Не удалось прочитать архив выгрузки 1С — {exc}") from exc


def binary_form_xml(source, form=None, *, ibcmd=None, temp_dir=None, uuid=None):
    """Вернуть исходный XML одной управляемой формы из файла 1С в байтах."""
    with export_layouts(source, ibcmd=ibcmd, temp_dir=temp_dir, selection=(form, uuid)) as layouts:
        return layouts.select(form, uuid=uuid)
