"""Разбор выражения для проверки представимости квалификаторов типа."""

import re
from dataclasses import dataclass

from .xmlio import FormError


def quote(text):
    return '"' + text.replace('"', '""').replace("\n", "\n|") + '"'


@dataclass(frozen=True)
class Ref:
    name: str


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple

    def check(self, minimum, maximum=None):
        if not minimum <= len(self.args) <= (minimum if maximum is None else maximum):
            raise FormError(f"Неверное количество параметров {self.name}")


def string(value):
    if not isinstance(value, str):
        raise FormError("Ожидается строка в кавычках")
    return value


# Сначала распознаём строковые литералы, чтобы // и ; внутри них были данными.
_LEX = re.compile(
    r"(?P<space>\s+)|(?P<comment>//[^\n]*)|(?P<annotation>&\w+)|"
    r'(?P<str>"(?:[^"\n]|\n[ \t]*\||"")*")|(?P<num>-?[0-9]+(?:\.[0-9]+)?)|'
    r"(?P<name>[^\W\d]\w*)|(?P<punct>[.,;=()])|(?P<invalid>.)"
)


def lex(text):
    tokens = []
    line = 1
    for m in _LEX.finditer(
        text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    ):
        kind, word = m.lastgroup, m[0]
        if kind == "invalid":
            raise FormError(f"Строка {line}: неожиданный символ {word!r}")
        elif kind != "space":
            tokens.append((kind, word, line))
        line += word.count("\n")
    tokens.append(("end", "", line))
    return tokens


class Parser:
    def __init__(self, source):
        self.tokens = lex(source)
        self.pos = 0

    @property
    def line(self):
        return self.tokens[self.pos][2]

    def take(self, word):
        if self.tokens[self.pos][1].casefold() == word.casefold():
            self.pos += 1
            return True
        return False

    def expect(self, word):
        if not self.take(word):
            raise FormError(f"Строка {self.line}: ожидается {word}")

    def name(self):
        kind, word, line = self.tokens[self.pos]
        if kind != "name":
            raise FormError(f"Строка {line}: ожидается имя, получено {word!r}")
        self.pos += 1
        return word.casefold()

    def expression(self, depth=0):
        if depth > 16:
            raise FormError(f"Строка {self.line}: слишком глубокое выражение")
        kind, word, _ = self.tokens[self.pos]
        if kind == "str":
            self.pos += 1
            return re.sub(r"\n[ \t]*\|", "\n", word[1:-1].replace('""', '"'))
        if kind == "num":
            self.pos += 1
            return Ref(word)
        new = self.take("новый")
        name = self.name()
        while self.take("."):
            name += "." + self.name()
        if not self.take("("):
            if new:
                return Call("новый " + name, ())
            return Ref(name)
        args = []
        if not self.take(")"):
            while True:
                if self.tokens[self.pos][1] in (",", ")"):
                    args.append(None)
                else:
                    args.append(self.expression(depth + 1))
                if self.take(")"):
                    break
                self.expect(",")
        return Call(("новый " if new else "") + name, tuple(args))
