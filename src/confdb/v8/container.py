# -*- coding: utf-8 -*-
"""Формат контейнеров 1С (32-битный и 64-битный): чтение оглавления и файлов.

Происхождение кода — NOTICE.md (v8unpack, MIT); только чтение, без сборки.
"""
import collections
import os
import tempfile
import zlib
from datetime import datetime, timedelta
from struct import calcsize, iter_unpack, unpack

from .container_doc import Document
from .helper import clear_dir, long_path

Header = collections.namedtuple('Header', 'first_empty_block_offset, default_block_size, count_files')
File = collections.namedtuple('File', 'name, size, created, modified, offset, first_block')
MAGIC_32 = b'\xff\xff\xff\x7f'
MAGIC_64 = b'\xff' * 8
_RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'} | {
    f'{prefix}{suffix}' for prefix in ('COM', 'LPT') for suffix in '123456789¹²³'
}


def validate_file_name(name):
    """Имена в оглавлении контейнера — одиночные имена файлов Windows."""
    if (not name or name.endswith(('.', ' '))
            or any(ord(char) < 32 or char in '\\/:*?"<>|' for char in name)
            or name.partition('.')[0].rstrip(' ').upper() in _RESERVED_NAMES):
        raise ValueError(f'Недопустимое имя файла в контейнере: {name!r}')


def inflate(chunks, dest):
    """Разжимает raw DEFLATE, ограничивая объём одной порции результата."""
    decoder = zlib.decompressobj(-15)
    for data in chunks:
        while data and not decoder.eof:
            dest.write(decoder.decompress(data, 1 << 20))
            data = decoder.unconsumed_tail
    while not decoder.eof:
        data = decoder.decompress(b'', 1 << 20)
        if not data:
            break
        dest.write(data)
    if not decoder.eof:
        raise ValueError('Неполный поток DEFLATE')


class Container:
    end_marker = 0x7fffffff
    header_fmt = '<4i'
    header_size = 16
    block_header_fmt = '<2s8s1s8s1s8s1s2s'
    block_header_size = 31
    block_header_fmt_size = 8
    index_fmt = 'i'
    default_block_size = 0x200
    index_block_size = 0x200

    def __init__(self):
        self.file = None
        self.offset = 0
        self.default_block_size = 0x200
        self.files = None
        self.size = 0
        self.file_size = 0

    def read(self, file, offset=0):
        self.offset = offset
        self.file_size = file.seek(0, os.SEEK_END)
        self.size = 0
        header = self.read_header(file)
        if header.default_block_size <= 0:
            raise ValueError(f'Недопустимый размер блока по смещению {offset}')

        self.file = file
        self.default_block_size = header.default_block_size
        #: Список файлов в контейнере
        self.files = self.read_files(self.file)

    def extract(self, dest_dir, deflate=False, recursive=False):
        """
        Распаковывает содержимое контейнера в каталог

        :param dest_dir: каталог распаковки
        :type dest_dir: string
        :param deflate: разархивировать содержимое файлов
        :type deflate: bool
        :param recursive: выполнять рекурсивно
        :type recursive: bool
        """

        clear_dir(dest_dir)
        if not self.files:
            print('Пустой контейнер = распаковывать нечего')
            return

        for file_obj in self.files.values():
            self.extract_file(self.file, file_obj, dest_dir, deflate, recursive)

    def extract_file(self, file, entry, path, deflate=False, recursive=False):
        chunks = Document(self).read_chunk(file, entry.offset, entry.first_block)
        write_entry(path, entry.name, chunks, deflate, recursive)

    def read_header(self, file):
        """
        Считывыет заголовок контейнера.

        :param file: объект файла контейнера
        :type file: BufferedReader
        :return: Заголовок контейнера
        :rtype: Header
        """
        file.seek(0 + self.offset)
        buff = file.read(calcsize(self.header_fmt))
        if len(buff) != self.header_size:
            raise ValueError(f'Неполный заголовок контейнера по смещению {self.offset}')
        header = unpack(self.header_fmt, buff)
        # if header[0] != self.end_marker:
        #     raise Exception('Bad container format')
        return Header(header[0], header[1], header[2])

    @classmethod
    def parse_datetime(cls, time):
        """
        Преобразует внутренний формат хранения дат файлов в контейнере в обычную дату

        :param time: внутреннее представление даты
        :type time: string
        :return: дата/время
        :rtype: datetime
        """
        # TODO проверить работу на *nix, т.к там начало эпохи - другая дата
        try:
            return datetime(1, 1, 1) + timedelta(microseconds=(time * 100))
        except OverflowError:
            return datetime(9999, 12, 31, 23, 59, 59)

    def read_files(self, file):
        """
        Считывает оглавление контейнера

        :param file: объект файла контейнера
        :type file: BufferedReader
        :return: словарь файлов в контейнере
        :rtype: OrderedDict
        """
        size = 0
        # Первый документ после заголовка содержит оглавление
        doc = Document(self)
        doc_data = doc.read(file, self.header_size, self.index_block_size)
        index_format = f'<3{self.index_fmt}'
        if len(doc_data) % calcsize(index_format):
            raise ValueError(f'Неполная запись оглавления контейнера по смещению {self.offset}')
        self.size += self.header_size + doc.full_size

        files = collections.OrderedDict()
        names = set()
        for file_description_offset, file_data_offset, marker in iter_unpack(index_format, doc_data):
            if marker != self.end_marker:
                raise ValueError(f'Не найден разделитель записи оглавления по смещению {self.offset}')
            doc = Document(self)
            doc_data = doc.read(file, file_description_offset)
            self.size += doc.full_size
            description_size = calcsize('<QQi')
            created, modified, _ = unpack('<QQi', doc_data[:description_size])
            # Из описания формата длина имени файла определяется точно, поэтому, теоретически, мусора быть не должно
            # По факту имя часто имеет в конце мусор, который чаще всего состоит из последовательности \x00 n-раз,
            # но иногда бывают и другие символы после \x00. Поэтому применяем вот такой костыль:
            name = doc_data[description_size:].decode('utf-16-le').partition('\x00')[0]
            validate_file_name(name)
            key = name.casefold()
            if key in names:
                raise ValueError(f'Повторяющееся имя файла в контейнере: {name!r}')
            names.add(key)

            doc = Document(self)
            first_block = doc.describe(file, file_data_offset, self.default_block_size)
            self.size += doc.full_size

            files[name] = File(name, first_block.doc_size, self.parse_datetime(created),
                               self.parse_datetime(modified), file_data_offset, first_block)
        return files


class Container64(Container):
    end_marker = 0xffffffffffffffff  # 18446744073709551615
    header_fmt = '<1Q3i'
    header_size = 20
    block_header_fmt = '<2s16s1s16s1s16s1s2s'
    block_header_fmt_size = 16
    block_header_size = 55
    index_fmt = 'Q'
    index_block_size = 0x10000


def write_entry(path, name, chunks, deflate=False, recursive=False):
    """Записывает файл и при необходимости раскрывает вложенный контейнер."""
    validate_file_name(name)
    file_path = long_path(os.path.join(path, name))
    with open(file_path, 'x+b' if recursive else 'xb') as dest:
        try:
            if deflate:
                inflate(chunks, dest)
            else:
                for chunk in chunks:
                    dest.write(chunk)
        except Exception as err:
            raise ValueError(f'Ошибка распаковки файла {name!r}: {err}') from err
        if not recursive:
            return
        dest.seek(0)
        magic = dest.read(8)
    if magic.startswith(MAGIC_32):
        container = Container()
    elif magic == MAGIC_64:
        container = Container64()
    else:
        return

    # Имя временного файла не зависит от имён соседних записей контейнера.
    fd, temp_path = tempfile.mkstemp(prefix='confdb_', dir=long_path(path))
    os.close(fd)
    try:
        os.replace(file_path, temp_path)
        with open(temp_path, 'rb') as src:
            container.read(src)
            container.extract(file_path, recursive=True)
    finally:
        os.unlink(temp_path)
