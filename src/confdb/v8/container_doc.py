# -*- coding: utf-8 -*-
"""Чтение документов и блоков из контейнеров 1С.

Происхождение кода — NOTICE.md (v8unpack, MIT); только чтение.
"""
import collections
from struct import unpack

Block = collections.namedtuple('Block', 'doc_size, current_block_size, next_block_offset')
READ_CHUNK = 1 << 20


class Document:
    def __init__(self, container):
        self.container = container
        self.full_size = 0

    def read(self, file, offset, min_block_size=0):
        block = self.describe(file, offset, min_block_size)
        return b''.join(self.read_chunk(file, offset, block))

    def describe(self, file, offset, min_block_size=0):
        """Считывает первый заголовок и вычисляет вклад документа в размер контейнера."""
        block = self.read_block(file, offset)
        doc_size = max(block.doc_size, min_block_size)
        if block.current_block_size and doc_size > block.current_block_size:
            count = (block.doc_size + block.current_block_size - 1) // block.current_block_size
            self.full_size = doc_size + count * min_block_size
            if min_block_size == self.container.index_block_size:
                self.full_size += self.container.index_block_size
        else:
            self.full_size = doc_size + self.container.block_header_size
        return block

    def read_chunk(self, file, offset, block):
        """Читает заявленный объём документа ограниченными порциями."""
        remaining = block.doc_size
        seen = set()
        while remaining:
            if offset in seen or not block.current_block_size:
                raise ValueError(f'Некорректная цепочка блоков по смещению {offset}')
            seen.add(offset)
            position = self.container.offset + offset + self.container.block_header_size
            size = min(block.current_block_size, remaining)
            if position + size > self.container.file_size:
                raise ValueError(f'Неполный блок данных по смещению {offset}')
            file.seek(position)
            remaining -= size
            while size:
                count = min(size, READ_CHUNK)
                data = file.read(count)
                if len(data) != count:
                    raise ValueError(f'Неполный блок данных по смещению {offset}')
                yield data
                size -= count
            if remaining:
                offset = block.next_block_offset
                if offset == self.container.end_marker:
                    raise ValueError(f'В документе не хватает {remaining} байт')
                block = self.read_block(file, offset)

    def read_block(self, file, offset):
        """Читает заголовок блока по смещению относительно начала контейнера."""
        position = self.container.offset + offset
        header_size = self.container.block_header_size
        if offset < self.container.header_size or position + header_size > self.container.file_size:
            raise ValueError(f'Смещение блока вне контейнера: {offset}')
        file.seek(position)
        data = file.read(header_size)
        if len(data) != header_size:
            raise ValueError(f'Неполный заголовок блока по смещению {offset}')
        header = unpack(self.container.block_header_fmt, data)
        block = Block(int(header[1], 16), int(header[3], 16), int(header[5], 16))
        if min(block) < 0:
            raise ValueError(f'Некорректный заголовок блока по смещению {offset}')
        return block
