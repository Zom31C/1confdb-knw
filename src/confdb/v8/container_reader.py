# -*- coding: utf-8 -*-
import concurrent.futures
import os
from itertools import islice

from . import helper
from . import progress
from .container import Container, Container64, MAGIC_32, write_entry
from .container_doc import READ_CHUNK
from .helper import long_path


def extract(filename, folder, deflate=True, recursive=True):
    """
    Распаковка контейнера. Сахар для ContainerReader

    :param filename: полное имя файла-контейнера
    :type filename: string
    :param folder: каталог назначения
    :type folder: string
    :param deflate: распаковка
    :type deflate: boolean
    :param recursive: рекурсивно достаем все контейнеры
    :type recursive: boolean
    """
    print(f'{"Распаковываем бинарник":30}:', end="")
    helper.clear_dir(folder)
    with open(long_path(filename), 'rb') as f:
        for index, container in enumerate(_read_containers(f)):
            container.extract(os.path.join(folder, str(index)), deflate, recursive)


def _read_containers(file):
    offset = 0
    while True:
        try:
            container = detect_format(file, offset)
        except EOFError:
            return
        container.read(file, offset)
        yield container
        offset += container.size


def detect_format(f, offset):
    f.seek(offset)
    first = f.read(8)
    if first.startswith(MAGIC_32):
        return Container()
    if not first:
        raise EOFError()
    return Container64()


def unpack(filename, folder):
    """Стадии 0–1 за один проход: читает сжатые документы прямо из исходника."""
    helper.clear_dir(folder)
    filename = long_path(filename)
    with open(filename, 'rb') as source:
        containers = list(_read_containers(source))
    if not containers:
        raise ValueError('Файл контейнера пуст')

    bar = progress.start('Разжимаем файлы контейнеров',
                         sum(entry.size for c in containers for entry in c.files.values()))

    def unpack_batch(container, dest, entries):
        # У каждого задания свой указатель чтения, seek разных потоков независимы.
        with open(filename, 'rb') as source:
            for entry in entries:
                container.extract_file(source, entry, dest, deflate=True, recursive=True)
                if bar.enabled:
                    bar.update(entry.size, entry.name)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
            futures = []
            for index, container in enumerate(containers):
                dest = os.path.join(folder, str(index))
                helper.makedirs(dest)
                entries = iter(container.files.values())
                for batch in iter(lambda: list(islice(entries, 128)), []):
                    futures.append(pool.submit(unpack_batch, container, dest, batch))
            try:
                for future in concurrent.futures.as_completed(futures):
                    future.result()
            except BaseException:
                for future in futures:
                    future.cancel()
                raise
    finally:
        progress.finish()


def decompress_and_extract(src_folder, dest_folder):
    helper.clear_dir(dest_folder)
    containers = os.listdir(src_folder)
    tasks = []
    total = 0
    show_progress = progress.is_enabled()
    for container in containers:
        _src_folder = os.path.join(src_folder, container)
        _dest_folder = os.path.join(dest_folder, container)
        helper.clear_dir(_dest_folder)
        for filename in os.listdir(_src_folder):
            # размер файла нужен только индикатору — без него это лишние getsize
            size = os.path.getsize(os.path.join(_src_folder, filename)) if show_progress else 0
            total += size
            tasks.append([_src_folder, filename, _dest_folder, size])

    bar = progress.start('Разжимаем файлы контейнеров', total)
    try:
        workers = min(8, os.cpu_count() or 1)
        if workers < 2 or len(tasks) < 2:
            for src_folder_, filename, dest_folder_, size in tasks:
                decompress_file_and_extract([src_folder_, filename, dest_folder_])
                bar.update(size, filename)
        else:
            # zlib снимает GIL на inflate, поэтому потоки дают реальную параллельность
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(decompress_file_and_extract, [s, f, d]): (f, size)
                    for s, f, d, size in tasks
                }
                for fut in concurrent.futures.as_completed(futures):
                    filename, size = futures[fut]
                    fut.result()
                    bar.update(size, filename)
    finally:
        progress.finish()


def decompress_file_and_extract(params):
    src_folder, filename, dest_folder = params
    src_path = os.path.join(src_folder, filename)
    with open(long_path(src_path), 'rb') as src:
        write_entry(dest_folder, filename, iter(lambda: src.read(READ_CHUNK), b''),
                    deflate=True, recursive=True)
