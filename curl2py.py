#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator, Sequence
from urllib.parse import quote, unquote, unquote_plus, urlencode

__version__ = "2.0.0"


class Curl2PyError(Exception):
    def __init__(self, message: str, position: int | None = None, source: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.position = position
        self.source = source

    def render(self) -> str:
        if self.position is None or self.source is None:
            return self.message
        pos = max(0, min(self.position, len(self.source)))
        line_start = self.source.rfind("\n", 0, pos) + 1
        line_end = self.source.find("\n", pos)
        if line_end == -1:
            line_end = len(self.source)
        line = self.source[line_start:line_end]
        column = pos - line_start
        if len(line) > 100:
            lo = max(0, column - 40)
            line = line[lo : lo + 100]
            column -= lo
        return f"{self.message} (at character {pos})\n  {line}\n  {' ' * column}^"

    def __str__(self) -> str:
        return self.message


class LexError(Curl2PyError):
    pass


class IncompleteInputError(LexError):
    pass


class ParseError(Curl2PyError):
    pass


class SemanticError(Curl2PyError):
    pass


class UnsupportedFeatureError(Curl2PyError):
    pass


class CodegenError(Curl2PyError):
    pass


def to_bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def normalize_text(text: str) -> str:
    try:
        return to_bytes(text).decode("utf-8", "surrogateescape")
    except UnicodeError:
        return text


def has_surrogates(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


@dataclass(frozen=True)
class Lit:
    text: str


@dataclass(frozen=True)
class Expr:
    source: str
    kind: str
    name: str | None = None
    default: str | None = None

    @property
    def is_simple_variable(self) -> bool:
        return self.kind == "var" and self.name is not None

    @property
    def reads_environment(self) -> bool:
        return self.kind in ("var", "default", "default-colon") and self.name is not None


Segment = Lit | Expr


@dataclass(frozen=True)
class Word:
    segments: tuple[Segment, ...] = ()
    start: int = 0
    end: int = 0
    raw: str = ""
    quoted: bool = False

    @staticmethod
    def literal(text: str) -> "Word":
        return Word((Lit(text),) if text else ())

    @staticmethod
    def of(segments: Iterable[Segment]) -> "Word":
        merged: list[Segment] = []
        for seg in segments:
            if isinstance(seg, Lit):
                if not seg.text:
                    continue
                if has_surrogates(seg.text):
                    seg = Lit(normalize_text(seg.text))
                if merged and isinstance(merged[-1], Lit):
                    merged[-1] = Lit(normalize_text(merged[-1].text + seg.text))
                    continue
            merged.append(seg)
        return Word(tuple(merged))

    @property
    def is_literal(self) -> bool:
        return all(isinstance(s, Lit) for s in self.segments)

    @property
    def text(self) -> str:
        return "".join(s.text if isinstance(s, Lit) else s.source for s in self.segments)

    @property
    def literal_text(self) -> str:
        if not self.is_literal:
            raise SemanticError(f"value contains an unresolved shell expression: {self.text}")
        return self.text

    @property
    def expressions(self) -> list[Expr]:
        return [s for s in self.segments if isinstance(s, Expr)]

    def __bool__(self) -> bool:
        return bool(self.segments)

    def __len__(self) -> int:
        return len(self.text)

    def startswith(self, prefix: str) -> bool:
        return bool(self.segments) and isinstance(self.segments[0], Lit) and self.segments[0].text.startswith(prefix)

    def strip_prefix(self, count: int) -> "Word":
        if not self.segments or not isinstance(self.segments[0], Lit):
            return self
        first = self.segments[0]
        return Word.of((Lit(first.text[count:]),) + self.segments[1:])

    def find_literal(self, sep: str) -> tuple[int, int] | None:
        for index, seg in enumerate(self.segments):
            if isinstance(seg, Lit):
                at = seg.text.find(sep)
                if at != -1:
                    return index, at
        return None

    def partition(self, sep: str) -> tuple["Word", "Word | None"]:
        found = self.find_literal(sep)
        if found is None:
            return self, None
        index, at = found
        seg = self.segments[index]
        assert isinstance(seg, Lit)
        left = Word.of(self.segments[:index] + (Lit(seg.text[:at]),))
        right = Word.of((Lit(seg.text[at + len(sep) :]),) + self.segments[index + 1 :])
        return left, right

    def concat(self, other: "Word") -> "Word":
        return Word.of(self.segments + other.segments)

    def __add__(self, other: "Word") -> "Word":
        return self.concat(other)

    def map_literals(self, fn: Callable[[str], str]) -> "Word":
        return Word.of(Lit(fn(s.text)) if isinstance(s, Lit) else s for s in self.segments)

    def endswith(self, suffix: str) -> bool:
        return bool(self.segments) and isinstance(self.segments[-1], Lit) and self.segments[-1].text.endswith(suffix)


EMPTY = Word()


@dataclass(frozen=True)
class Token:
    kind: str
    word: Word | None
    start: int
    end: int
    text: str


WORD = "WORD"
OP = "OP"
NEWLINE = "NEWLINE"

_BLANK = " \t\r\f\v"
_OPERATOR_CHARS = "|&;<>()"
_NAME_START = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
_NAME_CHARS = _NAME_START + "0123456789"
_SPECIAL_PARAMS = "@*#?-$!0123456789"
_ANSI_SIMPLE = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}
_HEX = "0123456789abcdefABCDEF"
_OCT = "01234567"


def _byte_char(value: int) -> str:
    return chr(value) if value < 0x80 else chr(0xDC00 + value)


class PosixLexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.tokens: list[Token] = []

    def error(self, message: str, position: int | None = None, incomplete: bool = False) -> LexError:
        cls = IncompleteInputError if incomplete else LexError
        return cls(message, self.pos if position is None else position, self.text)

    def tokenize(self) -> list[Token]:
        text = self.text
        n = len(text)
        while self.pos < n:
            ch = text[self.pos]
            if ch in _BLANK:
                self.pos += 1
            elif ch == "\n":
                self.tokens.append(Token(NEWLINE, None, self.pos, self.pos + 1, "\n"))
                self.pos += 1
            elif ch == "\\" and text.startswith("\\\n", self.pos):
                self.pos += 2
            elif ch == "\\" and text.startswith("\\\r\n", self.pos):
                self.pos += 3
            elif ch == "#":
                while self.pos < n and text[self.pos] != "\n":
                    self.pos += 1
            elif ch in _OPERATOR_CHARS:
                self.read_operator()
            elif ch.isdigit() and self.redirect_ahead():
                self.read_operator()
            else:
                self.read_word()
        return self.tokens

    def redirect_ahead(self) -> bool:
        i = self.pos
        while i < len(self.text) and self.text[i].isdigit():
            i += 1
        return i < len(self.text) and self.text[i] in "<>" and i > self.pos and self.text[self.pos - 1 : self.pos] in ("", " ", "\t", "\n")

    def read_operator(self) -> None:
        text = self.text
        start = self.pos
        i = start
        while i < len(text) and text[i].isdigit():
            i += 1
        for op in ("<<<", "&>>", "&&", "||", ">>", "<<", "&>", ">&", "<&", ">|", ";;", "|&"):
            if text.startswith(op, i):
                i += len(op)
                break
        else:
            i += 1
        self.pos = i
        self.tokens.append(Token(OP, None, start, i, text[start:i]))

    def read_word(self) -> None:
        text = self.text
        n = len(text)
        start = self.pos
        segments: list[Segment] = []
        buf: list[str] = []
        quoted = False

        def flush() -> None:
            if buf:
                segments.append(Lit("".join(buf)))
                buf.clear()

        while self.pos < n:
            ch = text[self.pos]
            if ch in _BLANK or ch == "\n" or ch in _OPERATOR_CHARS:
                break
            if ch == "\\":
                if self.pos + 1 >= n:
                    raise self.error("trailing backslash at end of input", self.pos, incomplete=True)
                nxt = text[self.pos + 1]
                if nxt == "\n":
                    self.pos += 2
                elif nxt == "\r" and text.startswith("\r\n", self.pos + 1):
                    self.pos += 3
                else:
                    buf.append(nxt)
                    self.pos += 2
            elif ch == "~" and self.pos == start and (self.pos + 1 >= n or text[self.pos + 1] in "/ \t\n"):
                flush()
                segments.append(Expr("~", "tilde"))
                self.pos += 1
            elif ch == "'":
                quoted = True
                self.read_single(buf)
            elif ch == '"':
                quoted = True
                self.read_double(buf, segments, flush)
            elif ch == "$" and text.startswith("$'", self.pos):
                quoted = True
                self.pos += 2
                self.read_ansi(buf)
            elif ch == "$" and text.startswith('$"', self.pos):
                quoted = True
                self.pos += 1
                self.read_double(buf, segments, flush)
            elif ch == "$":
                self.read_dollar(buf, segments, flush)
            elif ch == "`":
                flush()
                segments.append(self.read_backtick())
            else:
                buf.append(ch)
                self.pos += 1
        flush()
        word = Word.of(segments)
        word = Word(word.segments, start, self.pos, text[start : self.pos], quoted)
        self.tokens.append(Token(WORD, word, start, self.pos, text[start : self.pos]))

    def read_single(self, buf: list[str]) -> None:
        start = self.pos
        end = self.text.find("'", start + 1)
        if end == -1:
            raise self.error("unterminated single quote", start, incomplete=True)
        buf.append(self.text[start + 1 : end])
        self.pos = end + 1

    def read_double(self, buf: list[str], segments: list[Segment], flush: Callable[[], None]) -> None:
        text = self.text
        n = len(text)
        start = self.pos
        self.pos += 1
        while True:
            if self.pos >= n:
                raise self.error("unterminated double quote", start, incomplete=True)
            ch = text[self.pos]
            if ch == '"':
                self.pos += 1
                return
            if ch == "\\":
                if self.pos + 1 >= n:
                    raise self.error("unterminated double quote", start, incomplete=True)
                nxt = text[self.pos + 1]
                if nxt == "\n":
                    self.pos += 2
                elif nxt == "\r" and text.startswith("\r\n", self.pos + 1):
                    self.pos += 3
                elif nxt in '$`"\\':
                    buf.append(nxt)
                    self.pos += 2
                else:
                    buf.append("\\")
                    self.pos += 1
            elif ch == "$":
                self.read_dollar(buf, segments, flush)
            elif ch == "`":
                flush()
                segments.append(self.read_backtick())
            else:
                buf.append(ch)
                self.pos += 1

    def read_dollar(self, buf: list[str], segments: list[Segment], flush: Callable[[], None]) -> None:
        text = self.text
        start = self.pos
        nxt = text[start + 1 : start + 2]
        if text.startswith("$((", start):
            flush()
            end = self.match_paren(start + 1, "arithmetic expansion")
            segments.append(Expr(text[start:end], "arith"))
            self.pos = end
        elif nxt == "(":
            flush()
            end = self.match_paren(start + 1, "command substitution")
            segments.append(Expr(text[start:end], "cmdsub"))
            self.pos = end
        elif nxt == "{":
            flush()
            end = self.match_brace(start + 1)
            body = text[start + 2 : end - 1]
            is_plain = bool(body) and body[0] in _NAME_START and all(c in _NAME_CHARS for c in body)
            default_form = None
            for op, kind in ((":-", "default-colon"), ("-", "default")):
                name, sep, dflt = body.partition(op)
                if sep and name and name[0] in _NAME_START and all(c in _NAME_CHARS for c in name) and not any(c in dflt for c in "$`{}\\'\""):
                    default_form = (kind, name, dflt)
                    break
            if default_form is not None:
                segments.append(Expr(text[start:end], default_form[0], default_form[1], default_form[2]))
            else:
                segments.append(Expr(text[start:end], "var" if is_plain else "param", body if is_plain else None))
            self.pos = end
        elif nxt and nxt in _NAME_START:
            flush()
            end = start + 1
            while end < len(text) and text[end] in _NAME_CHARS:
                end += 1
            segments.append(Expr(text[start:end], "var", text[start + 1 : end]))
            self.pos = end
        elif nxt and nxt in _SPECIAL_PARAMS:
            flush()
            segments.append(Expr(text[start : start + 2], "special"))
            self.pos = start + 2
        else:
            buf.append("$")
            self.pos += 1

    def match_paren(self, open_at: int, what: str) -> int:
        text = self.text
        n = len(text)
        depth = 0
        i = open_at
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                j = text.find("'", i + 1)
                if j == -1:
                    break
                i = j + 1
                continue
            if ch == '"':
                i += 1
                while i < n and text[i] != '"':
                    i += 2 if text[i] == "\\" else 1
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise self.error(f"unterminated {what}", open_at - 1, incomplete=True)

    def match_brace(self, open_at: int) -> int:
        text = self.text
        n = len(text)
        depth = 0
        i = open_at
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise self.error("unterminated parameter expansion", open_at - 1, incomplete=True)

    def read_backtick(self) -> Expr:
        text = self.text
        start = self.pos
        i = start + 1
        while i < len(text):
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "`":
                self.pos = i + 1
                return Expr(text[start : i + 1], "cmdsub")
            i += 1
        raise self.error("unterminated backtick command substitution", start, incomplete=True)

    def read_ansi(self, buf: list[str]) -> None:
        text = self.text
        n = len(text)
        start = self.pos - 2
        while True:
            if self.pos >= n:
                raise self.error("unterminated $'...' string", start, incomplete=True)
            ch = text[self.pos]
            if ch == "'":
                self.pos += 1
                return
            if ch != "\\":
                buf.append(ch)
                self.pos += 1
                continue
            if self.pos + 1 >= n:
                raise self.error("unterminated $'...' string", start, incomplete=True)
            nxt = text[self.pos + 1]
            if nxt in _ANSI_SIMPLE:
                buf.append(_ANSI_SIMPLE[nxt])
                self.pos += 2
            elif nxt == "\n":
                self.pos += 2
            elif nxt in _OCT:
                j = self.pos + 1
                digits = ""
                while j < n and len(digits) < 3 and text[j] in _OCT:
                    digits += text[j]
                    j += 1
                buf.append(_byte_char(int(digits, 8) & 0xFF))
                self.pos = j
            elif nxt == "x":
                j = self.pos + 2
                digits = ""
                while j < n and len(digits) < 2 and text[j] in _HEX:
                    digits += text[j]
                    j += 1
                if not digits:
                    buf.append("\\x")
                else:
                    buf.append(_byte_char(int(digits, 16)))
                self.pos = j
            elif nxt in "uU":
                width = 4 if nxt == "u" else 8
                j = self.pos + 2
                digits = ""
                while j < n and len(digits) < width and text[j] in _HEX:
                    digits += text[j]
                    j += 1
                if not digits:
                    buf.append("\\" + nxt)
                else:
                    code = int(digits, 16)
                    if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                        raise self.error("invalid unicode escape in $'...' string", self.pos)
                    buf.append(chr(code))
                self.pos = j
            elif nxt == "c" and self.pos + 2 < n:
                buf.append(chr(ord(text[self.pos + 2]) & 0x1F))
                self.pos += 3
            else:
                buf.append("\\" + nxt)
                self.pos += 2


class CmdLexer:
    def __init__(self, text: str) -> None:
        self.original = text
        self.text, self.offsets, self.escaped = self.strip_carets(text)
        self.pos = 0
        self.tokens: list[Token] = []

    @staticmethod
    def strip_carets(text: str) -> tuple[str, list[int], set[int]]:
        out: list[str] = []
        offsets: list[int] = []
        escaped: set[int] = set()
        in_quote = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == '"':
                in_quote = not in_quote
                out.append(ch)
                offsets.append(i)
                i += 1
            elif ch == "^" and not in_quote:
                if i + 1 >= n:
                    i += 1
                elif text[i + 1] == "\n":
                    i += 2
                elif text.startswith("\r\n", i + 1):
                    i += 3
                else:
                    if text[i + 1] in "|&<>":
                        escaped.add(len(out))
                    out.append(text[i + 1])
                    offsets.append(i + 1)
                    i += 2
            else:
                out.append(ch)
                offsets.append(i)
                i += 1
        return "".join(out), offsets, escaped

    def origin(self, pos: int) -> int:
        if not self.offsets:
            return 0
        return self.offsets[min(pos, len(self.offsets) - 1)] if pos < len(self.offsets) else len(self.original)

    def tokenize(self) -> list[Token]:
        text = self.text
        n = len(text)
        while self.pos < n:
            ch = text[self.pos]
            if ch in _BLANK:
                self.pos += 1
            elif ch == "\n":
                self.tokens.append(Token(NEWLINE, None, self.origin(self.pos), self.origin(self.pos) + 1, "\n"))
                self.pos += 1
            elif ch in "|&<>" and self.pos not in self.escaped:
                start = self.pos
                self.pos += 2 if text.startswith(("&&", "||", ">>"), self.pos) else 1
                self.tokens.append(Token(OP, None, self.origin(start), self.origin(self.pos - 1) + 1, text[start : self.pos]))
            else:
                self.read_word()
        return self.tokens

    def read_word(self) -> None:
        text = self.text
        n = len(text)
        start = self.pos
        segments: list[Segment] = []
        buf: list[str] = []
        quoted = False
        in_quote = False

        def flush() -> None:
            if buf:
                segments.append(Lit("".join(buf)))
                buf.clear()

        while self.pos < n:
            ch = text[self.pos]
            if not in_quote and (ch in _BLANK or ch == "\n" or (ch in "|&<>" and self.pos not in self.escaped)):
                break
            if ch == "\\":
                j = self.pos
                while j < n and text[j] == "\\":
                    j += 1
                count = j - self.pos
                if j < n and text[j] == '"':
                    buf.append("\\" * (count // 2))
                    if count % 2:
                        buf.append('"')
                        self.pos = j + 1
                    else:
                        self.pos = j
                else:
                    buf.append("\\" * count)
                    self.pos = j
            elif ch == '"':
                quoted = True
                if in_quote and text.startswith('""', self.pos):
                    buf.append('"')
                    self.pos += 2
                else:
                    in_quote = not in_quote
                    self.pos += 1
            elif ch == "%":
                end = text.find("%", self.pos + 1)
                name = text[self.pos + 1 : end] if end != -1 else ""
                if end != -1 and name and all(c in _NAME_CHARS for c in name):
                    flush()
                    segments.append(Expr(text[self.pos : end + 1], "var", name))
                    self.pos = end + 1
                else:
                    buf.append(ch)
                    self.pos += 1
            else:
                buf.append(ch)
                self.pos += 1
        if in_quote:
            raise IncompleteInputError("unterminated double quote", self.origin(start), self.original)
        flush()
        word = Word.of(segments)
        word = Word(word.segments, self.origin(start), self.origin(self.pos - 1) + 1, text[start : self.pos], quoted)
        self.tokens.append(Token(WORD, word, word.start, word.end, text[start : self.pos]))


def detect_dialect(text: str) -> str:
    if text.lstrip().lower().startswith("curl.exe"):
        return "cmd"
    lines = text.splitlines()
    ends_backslash = any(line.endswith("\\") for line in lines)
    ends_caret = any(line.endswith((" ^", "\t^")) for line in lines)
    if ends_backslash:
        return "posix"
    if ends_caret:
        return "cmd"
    if '^"' in text and "'" not in text:
        return "cmd"
    return "posix"


def tokenize(text: str, dialect: str = "auto") -> list[Token]:
    if dialect == "auto":
        dialect = detect_dialect(text)
    if dialect == "cmd":
        return CmdLexer(text).tokenize()
    if dialect == "posix":
        return PosixLexer(text).tokenize()
    raise ValueError(f"unknown dialect: {dialect}")


@dataclass
class Redirect:
    operator: str
    target: Word | None
    start: int


@dataclass
class Command:
    words: list[Word]
    redirects: list[Redirect]
    terminator: str
    start: int
    end: int
    assignments: list[Word] = field(default_factory=list)
    piped_from_previous: bool = False
    piped_to_next: bool = False


_COMMAND_TERMINATORS = {";", "&&", "||", "|", "&", "|&", ";;"}
_REDIRECT_OPS = (">", ">>", "<", ">|", "&>", "&>>", ">&", "<&", "<<<", "<<")


def _is_redirect(op: str) -> bool:
    stripped = op.lstrip("0123456789")
    return stripped in _REDIRECT_OPS


def split_commands(tokens: Sequence[Token], source: str) -> list[Command]:
    commands: list[Command] = []
    words: list[Word] = []
    redirects: list[Redirect] = []
    start: int | None = None
    pipe_in = False
    i = 0

    def finish(terminator: str, end: int) -> None:
        nonlocal words, redirects, start, pipe_in
        if words or redirects:
            cmd = Command(words, redirects, terminator, start if start is not None else end, end)
            cmd.piped_from_previous = pipe_in
            cmd.piped_to_next = terminator in ("|", "|&")
            commands.append(cmd)
        pipe_in = terminator in ("|", "|&")
        words = []
        redirects = []
        start = None

    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == WORD:
            assert tok.word is not None
            if start is None:
                start = tok.start
            words.append(tok.word)
        elif tok.kind == NEWLINE:
            finish("\n", tok.start)
        elif tok.text in _COMMAND_TERMINATORS:
            finish(tok.text, tok.start)
        elif _is_redirect(tok.text):
            op = tok.text.lstrip("0123456789")
            if op == "<<":
                raise UnsupportedFeatureError("here-documents (<<) are not supported; put the body in a file or inline it with -d", tok.start, source)
            if start is None:
                start = tok.start
            target: Word | None = None
            if i + 1 < len(tokens) and tokens[i + 1].kind == WORD:
                target = tokens[i + 1].word
                i += 1
            redirects.append(Redirect(tok.text, target, tok.start))
        elif tok.text in ("(", ")"):
            raise UnsupportedFeatureError("subshells and grouped commands are not supported", tok.start, source)
        else:
            raise LexError(f"unsupported shell operator {tok.text!r}", tok.start, source)
        i += 1
    finish("\n", len(source))
    return commands


_ASSIGNMENT_CHARS = _NAME_CHARS


def _is_assignment(word: Word) -> bool:
    if not word.segments or not isinstance(word.segments[0], Lit):
        return False
    head = word.segments[0].text
    eq = head.find("=")
    if eq <= 0:
        return False
    name = head[:eq]
    return name[0] in _NAME_START and all(c in _ASSIGNMENT_CHARS for c in name)


def _is_curl_program(word: Word) -> bool:
    if not word.is_literal:
        return False
    name = word.text.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in ("curl", "curl.exe")


def locate_curl_commands(commands: Sequence[Command]) -> list[Command]:
    found: list[Command] = []
    for cmd in commands:
        words = list(cmd.words)
        assignments: list[Word] = []
        while words and _is_assignment(words[0]):
            assignments.append(words.pop(0))
        while words and words[0].is_literal and words[0].text in ("$", "%", ">", "sudo", "command", "exec", "time", "nohup", "noglob"):
            words.pop(0)
        if words and _is_curl_program(words[0]):
            cmd.words = words
            cmd.assignments = assignments
            found.append(cmd)
    return found


@dataclass(frozen=True)
class OptionSpec:
    name: str
    short: str | None
    takes_arg: bool
    status: str
    group: str
    aliases: tuple[str, ...] = ()
    negatable: bool = False

    @property
    def long_names(self) -> tuple[str, ...]:
        return (self.name,) + self.aliases


def _o(name: str, short: str | None, arg: bool, status: str, group: str, aliases: tuple[str, ...] = (), negatable: bool = False) -> OptionSpec:
    return OptionSpec(name, short, arg, status, group, aliases, negatable)


OPTION_SPECS: tuple[OptionSpec, ...] = (
    _o("request", "X", True, "supported", "method"),
    _o("header", "H", True, "supported", "headers"),
    _o("data", "d", True, "supported", "body"),
    _o("data-raw", None, True, "supported", "body"),
    _o("data-binary", None, True, "supported", "body"),
    _o("data-ascii", None, True, "supported", "body"),
    _o("data-urlencode", None, True, "supported", "body"),
    _o("json", None, True, "supported", "body"),
    _o("form", "F", True, "supported", "body"),
    _o("form-string", None, True, "supported", "body"),
    _o("upload-file", "T", True, "supported", "body"),
    _o("get", "G", False, "supported", "method"),
    _o("head", "I", False, "supported", "method"),
    _o("url", None, True, "supported", "url"),
    _o("url-query", None, True, "supported", "url"),
    _o("cookie", "b", True, "supported", "cookies"),
    _o("cookie-jar", "c", True, "supported", "cookies"),
    _o("junk-session-cookies", "j", False, "supported", "cookies"),
    _o("user", "u", True, "supported", "auth"),
    _o("basic", None, False, "supported", "auth", negatable=True),
    _o("digest", None, False, "supported", "auth", negatable=True),
    _o("ntlm", None, False, "partial", "auth", negatable=True),
    _o("negotiate", None, False, "unsupported", "auth", negatable=True),
    _o("anyauth", None, False, "partial", "auth"),
    _o("oauth2-bearer", None, True, "supported", "auth"),
    _o("aws-sigv4", None, True, "unsupported", "auth"),
    _o("netrc", "n", False, "partial", "auth", negatable=True),
    _o("netrc-optional", None, False, "partial", "auth"),
    _o("netrc-file", None, True, "unsupported", "auth"),
    _o("user-agent", "A", True, "supported", "headers"),
    _o("referer", "e", True, "supported", "headers"),
    _o("range", "r", True, "supported", "headers"),
    _o("location", "L", False, "supported", "redirect", negatable=True),
    _o("location-trusted", None, False, "partial", "redirect"),
    _o("max-redirs", None, True, "supported", "redirect"),
    _o("post301", None, False, "unsupported", "redirect"),
    _o("post302", None, False, "unsupported", "redirect"),
    _o("post303", None, False, "unsupported", "redirect"),
    _o("max-time", "m", True, "supported", "timeout"),
    _o("connect-timeout", None, True, "supported", "timeout"),
    _o("expect100-timeout", None, True, "ignored", "timeout"),
    _o("insecure", "k", False, "supported", "tls", negatable=True),
    _o("cacert", None, True, "supported", "tls"),
    _o("capath", None, True, "supported", "tls"),
    _o("cert", "E", True, "supported", "tls"),
    _o("key", None, True, "supported", "tls"),
    _o("cert-type", None, True, "ignored", "tls"),
    _o("key-type", None, True, "ignored", "tls"),
    _o("pass", None, True, "unsupported", "tls"),
    _o("ciphers", None, True, "unsupported", "tls"),
    _o("tlsv1", "1", False, "unsupported", "tls"),
    _o("tlsv1.0", None, False, "unsupported", "tls"),
    _o("tlsv1.1", None, False, "unsupported", "tls"),
    _o("tlsv1.2", None, False, "unsupported", "tls"),
    _o("tlsv1.3", None, False, "unsupported", "tls"),
    _o("tls-max", None, True, "unsupported", "tls"),
    _o("ssl-no-revoke", None, False, "ignored", "tls"),
    _o("proxy-insecure", None, False, "unsupported", "proxy"),
    _o("compressed", None, False, "supported", "compression", negatable=True),
    _o("raw", None, False, "unsupported", "compression"),
    _o("tr-encoding", None, False, "ignored", "compression"),
    _o("http1.0", "0", False, "unsupported", "http"),
    _o("http1.1", None, False, "supported", "http"),
    _o("http2", None, False, "backend", "http"),
    _o("http2-prior-knowledge", None, False, "backend", "http"),
    _o("http3", None, False, "unsupported", "http"),
    _o("http3-only", None, False, "unsupported", "http"),
    _o("proxy", "x", True, "supported", "proxy"),
    _o("proxy-user", "U", True, "supported", "proxy"),
    _o("proxytunnel", "p", False, "ignored", "proxy"),
    _o("noproxy", None, True, "partial", "proxy"),
    _o("socks4", None, True, "supported", "proxy"),
    _o("socks4a", None, True, "supported", "proxy"),
    _o("socks5", None, True, "supported", "proxy"),
    _o("socks5-hostname", None, True, "supported", "proxy"),
    _o("verbose", "v", False, "ignored", "output"),
    _o("silent", "s", False, "ignored", "output", negatable=True),
    _o("show-error", "S", False, "ignored", "output", negatable=True),
    _o("output", "o", True, "supported", "output"),
    _o("remote-name", "O", False, "supported", "output"),
    _o("remote-name-all", None, False, "partial", "output"),
    _o("include", "i", False, "supported", "output"),
    _o("write-out", "w", True, "partial", "output"),
    _o("fail", "f", False, "supported", "output", negatable=True),
    _o("fail-with-body", None, False, "supported", "output"),
    _o("dump-header", "D", True, "supported", "output"),
    _o("create-dirs", None, False, "supported", "output"),
    _o("progress-bar", "#", False, "ignored", "output"),
    _o("no-progress-meter", None, False, "ignored", "output"),
    _o("no-buffer", "N", False, "ignored", "output", negatable=True),
    _o("stderr", None, True, "ignored", "output"),
    _o("trace", None, True, "ignored", "output"),
    _o("trace-ascii", None, True, "ignored", "output"),
    _o("trace-time", None, False, "ignored", "output"),
    _o("path-as-is", None, False, "supported", "url"),
    _o("globoff", "g", False, "supported", "url"),
    _o("ipv4", "4", False, "ignored", "network"),
    _o("ipv6", "6", False, "ignored", "network"),
    _o("resolve", None, True, "unsupported", "network"),
    _o("connect-to", None, True, "unsupported", "network"),
    _o("interface", None, True, "unsupported", "network"),
    _o("local-port", None, True, "unsupported", "network"),
    _o("keepalive-time", None, True, "ignored", "network"),
    _o("no-keepalive", None, False, "ignored", "network"),
    _o("tcp-nodelay", None, False, "ignored", "network"),
    _o("limit-rate", None, True, "unsupported", "network"),
    _o("max-filesize", None, True, "unsupported", "network"),
    _o("retry", None, True, "unsupported", "network"),
    _o("retry-delay", None, True, "ignored", "network"),
    _o("retry-max-time", None, True, "ignored", "network"),
    _o("retry-connrefused", None, False, "ignored", "network"),
    _o("retry-all-errors", None, False, "ignored", "network"),
    _o("parallel", "Z", False, "ignored", "network"),
    _o("next", ":", False, "supported", "control"),
    _o("config", "K", True, "unsupported", "control"),
    _o("disable", "q", False, "ignored", "control"),
    _o("proxy-cacert", None, True, "unsupported", "proxy"),
    _o("proxy-cert", None, True, "unsupported", "proxy"),
    _o("proxy-key", None, True, "unsupported", "proxy"),
    _o("proxy-header", None, True, "unsupported", "proxy"),
    _o("proxy-basic", None, False, "ignored", "proxy"),
    _o("proxy-digest", None, False, "unsupported", "proxy"),
    _o("proxy-ntlm", None, False, "unsupported", "proxy"),
    _o("proxy-negotiate", None, False, "unsupported", "proxy"),
    _o("proxy-anyauth", None, False, "unsupported", "proxy"),
    _o("pinnedpubkey", None, True, "unsupported", "tls"),
    _o("crlfile", None, True, "unsupported", "tls"),
    _o("cert-status", None, False, "unsupported", "tls"),
    _o("tls13-ciphers", None, True, "unsupported", "tls"),
    _o("ssl", None, False, "ignored", "tls"),
    _o("ssl-reqd", None, False, "ignored", "tls"),
    _o("no-alpn", None, False, "ignored", "tls"),
    _o("unix-socket", None, True, "unsupported", "network"),
    _o("abstract-unix-socket", None, True, "unsupported", "network"),
    _o("request-target", None, True, "unsupported", "method"),
    _o("dns-servers", None, True, "unsupported", "network"),
    _o("doh-url", None, True, "unsupported", "network"),
    _o("haproxy-protocol", None, False, "unsupported", "network"),
    _o("proto", None, True, "unsupported", "network"),
    _o("proto-redir", None, True, "unsupported", "redirect"),
    _o("hsts", None, True, "unsupported", "network"),
    _o("alt-svc", None, True, "unsupported", "network"),
    _o("speed-limit", "Y", True, "unsupported", "timeout"),
    _o("speed-time", "y", True, "unsupported", "timeout"),
    _o("time-cond", "z", True, "unsupported", "headers"),
    _o("remote-time", "R", False, "unsupported", "output"),
    _o("remote-header-name", "J", False, "unsupported", "output"),
    _o("ignore-content-length", None, False, "unsupported", "http"),
    _o("fail-early", None, False, "ignored", "control"),
    _o("happy-eyeballs-timeout-ms", None, True, "ignored", "network"),
    _o("tcp-fastopen", None, False, "ignored", "network"),
)


def _build_registry() -> tuple[dict[str, OptionSpec], dict[str, OptionSpec]]:
    longs: dict[str, OptionSpec] = {}
    shorts: dict[str, OptionSpec] = {}
    for spec in OPTION_SPECS:
        for name in spec.long_names:
            if name in longs:
                raise RuntimeError(f"duplicate option name {name}")
            longs[name] = spec
        if spec.short:
            if spec.short in shorts:
                raise RuntimeError(f"duplicate short option {spec.short}")
            shorts[spec.short] = spec
    return longs, shorts


LONG_OPTIONS, SHORT_OPTIONS = _build_registry()
SPEC_BY_NAME: dict[str, OptionSpec] = {spec.name: spec for spec in OPTION_SPECS}


@dataclass
class ParsedOption:
    spec: OptionSpec
    spelling: str
    value: Word | None
    index: int
    position: int
    negated: bool = False
    via_equals: bool = False

    @property
    def name(self) -> str:
        return self.spec.name


@dataclass
class ParsedCommand:
    program: Word
    options: list[ParsedOption]
    urls: list[tuple[Word, int]]
    source: str
    redirects: list[Redirect] = field(default_factory=list)
    assignments: list[Word] = field(default_factory=list)
    piped_from_previous: bool = False
    piped_to_next: bool = False
    additional: list["ParsedCommand"] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)


def _suggest(name: str, candidates: Iterable[str]) -> str:
    import difflib

    close = difflib.get_close_matches(name, list(candidates), n=1, cutoff=0.6)
    return f"; did you mean --{close[0]}?" if close else ""


def _lookup_long(name: str, position: int, source: str) -> tuple[OptionSpec, bool]:
    if name in LONG_OPTIONS:
        return LONG_OPTIONS[name], False
    if name.startswith("no-") and name[3:] in LONG_OPTIONS and LONG_OPTIONS[name[3:]].negatable:
        return LONG_OPTIONS[name[3:]], True
    matches = sorted({LONG_OPTIONS[n].name for n in LONG_OPTIONS if n.startswith(name)})
    if len(matches) == 1:
        return SPEC_BY_NAME[matches[0]], False
    if len(matches) > 1:
        shown = ", ".join("--" + m for m in matches[:6])
        raise ParseError(f"ambiguous option --{name}: could be {shown}", position, source)
    raise ParseError(f"unknown option --{name}{_suggest(name, LONG_OPTIONS)}", position, source)


class OptionParser:
    def __init__(self, words: Sequence[Word], source: str) -> None:
        self.words = list(words)
        self.source = source
        self.i = 0
        self.index = 0

    def parse(self) -> ParsedCommand:
        program = self.words[0]
        self.i = 1
        parsed = ParsedCommand(program, [], [], self.source)
        words = self.words
        options_done = False
        while self.i < len(words):
            word = words[self.i]
            self.i += 1
            head = word.segments[0].text if word.segments and isinstance(word.segments[0], Lit) else None
            if not options_done and head == "--" and len(word.segments) == 1:
                options_done = True
                continue
            if options_done or head is None or not head.startswith("-") or head == "-":
                parsed.urls.append((word, word.start))
                continue
            if head.startswith("--"):
                option = self.parse_long(word, head)
            else:
                options = self.parse_short(word, head)
                for opt in options:
                    parsed.options.append(opt)
                option = None
                if any(o.name == "next" for o in options):
                    self.finish_next(parsed)
                    return parsed
            if option is not None:
                parsed.options.append(option)
                if option.name == "next":
                    self.finish_next(parsed)
                    return parsed
        return parsed

    def finish_next(self, parsed: ParsedCommand) -> None:
        rest = self.words[self.i :]
        if rest:
            sub = OptionParser([parsed.program] + rest, self.source).parse()
            parsed.additional = [sub] + sub.additional
            sub.additional = []
        else:
            parsed.additional = []

    def take_value(self, spelling: str, word: Word) -> Word:
        if self.i >= len(self.words):
            raise ParseError(f"option {spelling} requires an argument", word.start, self.source)
        value = self.words[self.i]
        self.i += 1
        return value

    def parse_long(self, word: Word, head: str) -> ParsedOption:
        first = word.segments[0]
        assert isinstance(first, Lit)
        eq = first.text.find("=")
        if eq != -1:
            name = first.text[2:eq]
            attached: Word | None = Word.of((Lit(first.text[eq + 1 :]),) + word.segments[1:])
        else:
            name = first.text[2:]
            attached = None
            if len(word.segments) > 1:
                raise ParseError("option name contains an unresolved shell expression", word.start, self.source)
        if not name:
            raise ParseError("empty option name", word.start, self.source)
        spec, negated = _lookup_long(name, word.start, self.source)
        spelling = "--" + name
        value: Word | None = None
        if spec.takes_arg and not negated:
            value = attached if attached is not None else self.take_value(spelling, word)
        elif attached is not None:
            raise ParseError(f"option {spelling} does not take an argument", word.start, self.source)
        opt = ParsedOption(spec, spelling, value, self.index, word.start, negated, attached is not None)
        self.index += 1
        return opt

    def parse_short(self, word: Word, head: str) -> list[ParsedOption]:
        out: list[ParsedOption] = []
        k = 1
        while k < len(head):
            ch = head[k]
            spec = SHORT_OPTIONS.get(ch)
            if spec is None:
                raise ParseError(f"unknown option -{ch}", word.start + k, self.source)
            spelling = "-" + ch
            if spec.takes_arg:
                rest = word.strip_prefix(k + 1)
                value = rest if rest else self.take_value(spelling, word)
                out.append(ParsedOption(spec, spelling, value, self.index, word.start + k, False, False))
                self.index += 1
                return out
            out.append(ParsedOption(spec, spelling, None, self.index, word.start + k))
            self.index += 1
            k += 1
        if len(word.segments) > 1:
            raise ParseError("option cluster contains an unresolved shell expression", word.start, self.source)
        return out


_BODY_OPTIONS = ("data", "data-raw", "data-binary", "data-ascii", "data-urlencode", "json")


def check_conflicts(parsed: ParsedCommand) -> None:
    present: dict[str, ParsedOption] = {}
    for opt in parsed.options:
        if opt.negated:
            continue
        present.setdefault(opt.name, opt)
    body = next((present[n] for n in _BODY_OPTIONS if n in present), None)
    form = present.get("form") or present.get("form-string")
    upload = present.get("upload-file")
    head = present.get("head")
    if "fail" in present and "fail-with-body" in present:
        raise ParseError("conflicting options: --fail and --fail-with-body are mutually exclusive", present["fail-with-body"].position, parsed.source)
    if body and form:
        raise ParseError(f"conflicting options: {body.spelling} and {form.spelling} cannot be combined (curl: only one HTTP request method may be selected)", form.position, parsed.source)
    if head:
        other = body or form or upload
        if other:
            raise ParseError(f"conflicting options: {head.spelling} cannot be combined with {other.spelling}", other.position, parsed.source)
    if upload and (form or body):
        other = form or body
        assert other is not None
        raise ParseError(f"conflicting options: {upload.spelling} and {other.spelling} cannot be combined", other.position, parsed.source)


def parse_command(command: Command, source: str) -> ParsedCommand:
    parsed = OptionParser(command.words, source).parse()
    parsed.redirects = command.redirects
    parsed.assignments = command.assignments
    parsed.piped_from_previous = command.piped_from_previous
    parsed.piped_to_next = command.piped_to_next
    check_conflicts(parsed)
    return parsed


def parse_text(text: str, dialect: str = "auto") -> list[ParsedCommand]:
    if not text.strip():
        raise ParseError("input is empty", 0, text)
    tokens = tokenize(text, dialect)
    commands = locate_curl_commands(split_commands(tokens, text))
    if not commands:
        raise ParseError("no curl command found (the command must start with 'curl')", 0, text)
    return [parse_command(c, text) for c in commands]


def _word_split(word: Word, sep: str) -> list[Word]:
    parts: list[Word] = []
    rest: Word | None = word
    while rest is not None:
        left, rest = rest.partition(sep)
        parts.append(left)
    return parts


def _word_join(parts: Sequence[Word], sep: str) -> Word:
    out = Word()
    for i, part in enumerate(parts):
        if i:
            out = out.concat(Word.literal(sep))
        out = out.concat(part)
    return out


def _drop_last_char(word: Word) -> Word:
    segs = list(word.segments)
    if segs and isinstance(segs[-1], Lit):
        segs[-1] = Lit(segs[-1].text[:-1])
    return Word.of(segs)


def _word_strip(word: Word) -> Word:
    segs = list(word.segments)
    while segs and isinstance(segs[0], Lit):
        stripped = segs[0].text.lstrip(" \t")
        if stripped:
            segs[0] = Lit(stripped)
            break
        segs.pop(0)
    while segs and isinstance(segs[-1], Lit):
        stripped = segs[-1].text.rstrip(" \t\r\n")
        if stripped:
            segs[-1] = Lit(stripped)
            break
        segs.pop()
    return Word.of(segs)


@dataclass
class Diagnostic:
    code: str
    message: str
    severity: str = "warning"
    position: int | None = None

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.message}"


@dataclass
class HeaderEntry:
    name: Word
    value: Word | None
    mode: str
    origin: str
    position: int | None = None


@dataclass
class MergedHeader:
    name: Word
    value: Word | None
    origins: list[str]


@dataclass(frozen=True)
class Number:
    word: Word
    value: float | None

    @property
    def disabled(self) -> bool:
        return self.value == 0

    @property
    def is_int(self) -> bool:
        return self.value is not None and float(self.value).is_integer()


@dataclass(frozen=True)
class TextChunk:
    word: Word
    encoded: bool = False
    prefix: Word = EMPTY


@dataclass(frozen=True)
class FileChunk:
    path: Word | None
    strip_newlines: bool = False
    encoded: bool = False
    prefix: Word = EMPTY


Chunk = TextChunk | FileChunk


@dataclass
class DataBody:
    chunks: list[Chunk]
    binary: bool = False
    default_content_type: bool = False

    @property
    def literal(self) -> Word | None:
        if all(isinstance(c, TextChunk) and not c.encoded and c.word.is_literal and c.prefix.is_literal for c in self.chunks):
            out = Word()
            for c in self.chunks:
                assert isinstance(c, TextChunk)
                out = out.concat(c.prefix).concat(c.word)
            return out
        return None


@dataclass
class JsonBody:
    value: Any
    text: str


@dataclass
class FormBody:
    pairs: list[tuple[str, str]]
    text: str


@dataclass
class MultipartField:
    name: Word
    kind: str
    value: Word | None = None
    path: Word | None = None
    filename: Word | None = None
    derive_filename: bool = False
    content_type: Word | None = None
    headers: list[tuple[Word, Word]] = field(default_factory=list)


@dataclass
class MultipartBody:
    fields: list[MultipartField]


@dataclass
class UploadBody:
    path: Word | None


Body = DataBody | JsonBody | FormBody | MultipartBody | UploadBody


@dataclass
class CookieSpec:
    pairs: list[tuple[Word, Word]] | None = None
    header: Word | None = None
    files: list[Word] = field(default_factory=list)
    jar_out: Word | None = None
    junk_session: bool = False

    @property
    def has_inline(self) -> bool:
        return bool(self.pairs) or self.header is not None


@dataclass
class AuthSpec:
    scheme: str
    user: Word
    password: Word | None
    prompt: bool
    source: str


@dataclass
class ProxySpec:
    url: Word | None
    disabled: bool = False
    no_proxy: list[str] = field(default_factory=list)


@dataclass
class WriteOutPart:
    kind: str
    value: str


@dataclass
class OutputTarget:
    kind: str
    path: Word | None


@dataclass
class OutputSpec:
    targets: list[OutputTarget] = field(default_factory=list)
    print_headers: bool = False
    write_out: list[WriteOutPart] | None = None
    fail: bool = False
    fail_with_body: bool = False
    dump_header: Word | None = None
    create_dirs: bool = False


@dataclass
class FileRef:
    path: Word | None
    role: str


@dataclass
class UnsupportedOption:
    name: str
    spelling: str
    value: Word | None
    reason: str


@dataclass
class RequestIR:
    source: str
    options: list[ParsedOption]
    method: Word
    method_explicit: bool
    url: Word
    url_original: Word
    extra_urls: list[Word]
    query: list[tuple[str, str | None]]
    url_chunks: list[Chunk]
    headers: list[HeaderEntry]
    merged_headers: list[MergedHeader]
    cookies: CookieSpec
    auth: AuthSpec | None
    bearer: Word | None
    body: Body | None
    follow_redirects: bool
    max_redirs: Number | None
    timeout_total: Number | None
    timeout_connect: Number | None
    verify: bool
    ca_path: Word | None
    cert: Word | None
    key: Word | None
    proxy: ProxySpec | None
    compressed: bool
    http_version: str | None
    output: OutputSpec
    path_as_is: bool
    globoff: bool
    files: list[FileRef]
    unsupported: list[UnsupportedOption]
    diagnostics: list[Diagnostic]
    stdin_used: bool = False
    url_query_sep: str = "?"
    url_fragment: Word | None = None

    @property
    def warnings(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity != "info"]

    @property
    def needs_session(self) -> bool:
        return (
            self.cookies.jar_out is not None
            or bool(self.cookies.files)
            or (self.max_redirs is not None and self.follow_redirects)
            or self.prepared_url_required
        )

    @property
    def prepared_url_required(self) -> bool:
        if not self.path_as_is or not self.url.is_literal:
            return False
        path = self.url.text.split("://", 1)[-1]
        path = path[path.find("/") :] if "/" in path else ""
        path = path.split("?", 1)[0].split("#", 1)[0]
        return any(seg in (".", "..") for seg in path.split("/"))

    def validate(self) -> None:
        if not self.url:
            raise SemanticError("IR has no URL")
        if self.body is None and any(h.name.text.lower() == "content-length" for h in self.headers):
            return
        names = [m.name.text.lower() for m in self.merged_headers]
        if len(names) != len(set(names)):
            raise SemanticError("IR merged headers contain case-insensitive duplicates")


_CURL_MIME = {
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".htm": "text/html",
    ".html": "text/html",
    ".pdf": "application/pdf",
    ".xml": "application/xml",
}


def curl_mime_type(filename: str) -> str:
    dot = filename.rfind(".")
    if dot == -1:
        return "application/octet-stream"
    return _CURL_MIME.get(filename[dot:].lower(), "application/octet-stream")


def basename_of(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def curl_urlencode(text: str) -> str:
    return quote(text, safe="", errors="surrogateescape")


_JSON_RESERVED = ("NaN", "Infinity", "-Infinity")


def parse_json_exact(text: str) -> tuple[bool, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    def bad_constant(name: str) -> Any:
        raise ValueError(name)

    floats: list[str] = []

    def parse_float(s: str) -> float:
        floats.append(s)
        return float(s)

    if not text.strip():
        return False, None
    try:
        obj = json.loads(text, object_pairs_hook=pairs, parse_float=parse_float, parse_constant=bad_constant)
        json.dumps(obj, allow_nan=False)
    except (ValueError, RecursionError):
        return False, None
    for s in floats:
        try:
            if Decimal(s) != Decimal(repr(float(s))):
                return False, None
        except Exception:
            return False, None
    return True, obj


def _is_json_content_type(value: str) -> bool:
    main = value.split(";", 1)[0].strip().lower()
    return main == "application/json" or main.endswith("+json")


_HTTP_SCHEMES = ("http", "https")
_DEFAULT_PORT_HINT = "localhost"


def _scheme_of(word: Word) -> str | None:
    if not word.segments or not isinstance(word.segments[0], Lit):
        return None
    head = word.segments[0].text
    i = 0
    while i < len(head) and (head[i].isalnum() or head[i] in "+-."):
        i += 1
    if i > 0 and head[0].isalpha() and head.startswith("://", i):
        return head[:i].lower()
    return ""


def _find_authority_at(word: Word, after_scheme: int) -> tuple[int, int] | None:
    found: tuple[int, int] | None = None
    first = True
    for si, seg in enumerate(word.segments):
        if isinstance(seg, Expr):
            first = False
            continue
        start = after_scheme if first and si == 0 else 0
        first = False
        for ci in range(start, len(seg.text)):
            ch = seg.text[ci]
            if ch in "/?#":
                return found
            if ch == "@":
                found = (si, ci)
    return found


def _split_userinfo(url: Word) -> tuple[Word, Word | None, Word | None] | None:
    scheme = _scheme_of(url)
    if not scheme:
        return None
    head = url.segments[0]
    assert isinstance(head, Lit)
    after = len(scheme) + 3
    at = _find_authority_at(url, after)
    if at is None:
        return None
    si, ci = at
    prefix_segments: list[Segment] = [Lit(head.text[:after])]
    user_segments: list[Segment] = []
    for idx, seg in enumerate(url.segments):
        if idx < si:
            user_segments.append(Lit(seg.text[after:]) if idx == 0 and isinstance(seg, Lit) else seg)
        elif idx == si:
            assert isinstance(seg, Lit)
            lo = after if idx == 0 else 0
            user_segments.append(Lit(seg.text[lo:ci]))
    tail_seg = url.segments[si]
    assert isinstance(tail_seg, Lit)
    rest = Word.of((Lit(tail_seg.text[ci + 1 :]),) + url.segments[si + 1 :])
    userinfo = Word.of(user_segments)
    user, password = userinfo.partition(":")
    clean = Word.of(tuple(prefix_segments) + rest.segments)
    return clean, user, password


def _decode_word(word: Word) -> Word:
    return word.map_literals(lambda s: unquote(s, errors="surrogateescape"))


GLOB_LIMIT = 100


def _glob_range(body: str) -> list[str]:
    spec, _, step_text = body.partition(":")
    lo, dash, hi = spec.partition("-")
    if not dash:
        raise ValueError(f"bad range specification [{body}]")
    step = 1
    if step_text:
        if not step_text.isdigit() or int(step_text) < 1:
            raise ValueError(f"bad step in [{body}]")
        step = int(step_text)
    if lo.isdigit() and hi.isdigit():
        a, b = int(lo), int(hi)
        if b < a:
            raise ValueError(f"descending range [{body}]")
        width = len(lo) if len(lo) > 1 and lo.startswith("0") else 0
        return [str(v).zfill(width) for v in range(a, b + 1, step)]
    if len(lo) == 1 and len(hi) == 1 and lo.isalpha() and hi.isalpha() and lo.isascii() and hi.isascii():
        if ord(hi) < ord(lo) or lo.isupper() != hi.isupper():
            raise ValueError(f"bad alphabetic range [{body}]")
        return [chr(c) for c in range(ord(lo), ord(hi) + 1, step)]
    raise ValueError(f"bad range specification [{body}]")


def _looks_like_ipv6(body: str) -> bool:
    return ":" in body and (body.count(":") >= 2 or "-" not in body)


def expand_url_glob(text: str, limit: int = GLOB_LIMIT) -> list[tuple[str, list[str]]] | None:
    parts: list[str | list[str]] = []
    lit: list[str] = []
    glob_seen = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in "{}[]\\":
            lit.append(text[i + 1])
            glob_seen = True
            i += 2
        elif ch == "{":
            end = text.find("}", i + 1)
            if end == -1:
                raise ValueError("unmatched brace")
            body = text[i + 1 : end]
            if "{" in body or not body:
                raise ValueError("bad brace set")
            parts.append("".join(lit))
            lit = []
            parts.append(body.split(","))
            glob_seen = True
            i = end + 1
        elif ch == "}":
            raise ValueError("unmatched close brace")
        elif ch == "[":
            end = text.find("]", i + 1)
            if end == -1:
                raise ValueError("unmatched bracket")
            body = text[i + 1 : end]
            if _looks_like_ipv6(body):
                lit.append(text[i : end + 1])
            else:
                parts.append("".join(lit))
                lit = []
                parts.append(_glob_range(body))
                glob_seen = True
            i = end + 1
        elif ch == "]":
            raise ValueError("unmatched close bracket")
        else:
            lit.append(ch)
            i += 1
    if not glob_seen:
        return None
    parts.append("".join(lit))
    total = 1
    for p in parts:
        if isinstance(p, list):
            total *= len(p)
    if total > limit:
        raise ValueError(f"expands to {total} URLs (limit {limit})")
    results: list[tuple[str, list[str]]] = [("", [])]
    for p in parts:
        if isinstance(p, str):
            results = [(u + p, m) for u, m in results]
        else:
            results = [(u + alt, m + [alt]) for u, m in results for alt in p]
    return results


def substitute_glob_refs(text: str, matches: Sequence[str]) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "#" and i + 1 < len(text) and text[i + 1].isdigit():
            j = i + 1
            while j < len(text) and text[j].isdigit():
                j += 1
            index = int(text[i + 1 : j])
            if 1 <= index <= len(matches):
                out.append(matches[index - 1])
                i = j
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


class Analyzer:
    def __init__(self, parsed: ParsedCommand) -> None:
        self.parsed = parsed
        self.source = parsed.source
        self.diagnostics: list[Diagnostic] = []
        self.files: list[FileRef] = []
        self.unsupported: list[UnsupportedOption] = []
        self.stdin_used = False
        self.pending_url_chunks: tuple[str, list[Chunk], Word | None] | None = None
        self.glob_matches: list[str] = []
        self.url_index = 0
        self.url_count = 1
        self.origin_index = 0
        self.origin_count = 1

    def diag(self, code: str, message: str, severity: str = "warning", position: int | None = None) -> None:
        self.diagnostics.append(Diagnostic(code, message, severity, position))

    def file(self, path: Word | None, role: str) -> None:
        self.files.append(FileRef(path, role))
        if path is None:
            self.stdin_used = True

    def number(self, opt: ParsedOption, integer: bool = False, minimum: float = 0.0) -> Number:
        assert opt.value is not None
        word = _word_strip(opt.value)
        if not word.is_literal:
            self.diag("unresolved-number", f"{opt.spelling} value {word.text} is a shell expression and is evaluated at runtime", "manual", opt.position)
            return Number(word, None)
        text = word.text
        digits = text[1:] if text[:1] in "+-" else text
        plain = digits.replace(".", "", 1)
        valid = plain.isascii() and plain.isdigit() and (not integer or "." not in digits)
        if not valid:
            kind = "an integer" if integer else "a number"
            raise SemanticError(f"option {opt.spelling} expects {kind}, got {text!r}", opt.position, self.source)
        value = float(text)
        if not math.isfinite(value):
            raise SemanticError(f"option {opt.spelling} value {text!r} is out of range", opt.position, self.source)
        if value < minimum:
            limit = "zero or greater" if minimum == 0 else f"{int(minimum)} or greater"
            raise SemanticError(f"option {opt.spelling} must be {limit}, got {text!r}", opt.position, self.source)
        return Number(word, value)

    def url_entries(self, scalar: dict[str, ParsedOption]) -> list[tuple[Word, list[str], int]]:
        urls = self.collect_urls()
        self.origin_count = len(urls)
        entries: list[tuple[Word, list[str], int]] = []
        globoff = "globoff" in scalar
        for origin, word in enumerate(urls):
            if globoff:
                entries.append((word, [], origin))
                continue
            if not word.is_literal:
                if any(isinstance(seg, Lit) and any(c in seg.text for c in "{}[]") for seg in word.segments):
                    self.diag("url-globbing", "the URL mixes shell expressions with [] or {} glob characters; curl would glob after expansion, this is not reproduced", "manual")
                entries.append((word, [], origin))
                continue
            try:
                expanded = expand_url_glob(word.text)
            except ValueError as exc:
                raise SemanticError(f"URL {word.text!r}: {exc} (curl would reject this URL; use -g/--globoff to send the characters literally)", None, self.source) from None
            if expanded is None:
                entries.append((word, [], origin))
                continue
            self.diag("url-globbing", f"{word.text!r} is a curl glob pattern and expands to {len(expanded)} URLs, converted as separate requests", "info")
            entries.extend((Word.literal(u), m, origin) for u, m in expanded)
        return entries

    def analyze(self, url_index: int = 0) -> RequestIR:
        parsed = self.parsed
        opts = parsed.options
        scalar: dict[str, ParsedOption] = {}
        for opt in opts:
            if opt.name in scalar and opt.name not in ("header", "data", "data-raw", "data-binary", "data-ascii", "data-urlencode", "json", "form", "form-string", "cookie", "output", "remote-name", "url", "url-query", "upload-file", "range", "user-agent", "referer"):
                if opt.spec.takes_arg and opt.value is not None and scalar[opt.name].value is not None and scalar[opt.name].value.text != opt.value.text:
                    self.diag("option-overridden", f"{scalar[opt.name].spelling} given more than once; the last value wins", "info", opt.position)
            scalar[opt.name] = opt

        for opt in opts:
            self.note_status(opt)

        self.note_context(parsed)

        entries = self.url_entries(scalar)
        if url_index >= len(entries):
            raise SemanticError(f"URL index {url_index} out of range ({len(entries)} URL(s))")
        url_original, self.glob_matches, self.origin_index = entries[url_index]
        url = url_original
        extra: list[Word] = []
        self.url_index = url_index
        self.url_count = len(entries)
        if len(entries) > 1:
            self.diag("multiple-urls", f"{len(entries)} URLs in this command; request {url_index + 1} of {len(entries)} (curl shares connections and cookies between them, generated requests are independent)", "info")
        if parsed.additional:
            self.diag("multiple-requests", f"--next separates {len(parsed.additional) + 1} requests; each is converted on its own", "info")

        url, url_user, url_password = self.prepare_url(url)

        headers = self.collect_headers(opts)
        method_opt = scalar.get("request")
        get_mode = "get" in scalar
        body, body_headers, query_chunks = self.build_body(opts, scalar, headers, get_mode)
        headers.extend(body_headers)

        if get_mode and body is not None:
            self.diag("get-ignored", "-G only moves -d style data into the query string; the multipart/upload body is kept", "warning", scalar["get"].position)

        method, explicit = self.pick_method(scalar, body, get_mode)
        if explicit and method.is_literal:
            lit = method.text
            if lit != lit.upper():
                self.diag("method-case", f"method {lit!r} is sent upper-cased by requests", "warning", method_opt.position if method_opt else None)

        if isinstance(body, UploadBody) and body.path is not None:
            url = self.append_upload_name(url, body.path)
        url = self.apply_query(url, query_chunks)
        residual = self.pending_url_chunks
        query = self.parse_query(url)

        cookies = self.build_cookies(opts, headers)
        auth, bearer = self.build_auth(opts, scalar, headers, url_user, url_password)
        self.derive_headers(opts, headers)
        headers.sort(key=lambda h: h.position if h.position is not None else 10**12)

        follow = "location" in scalar and not scalar["location"].negated
        if "location-trusted" in scalar:
            follow = True
            self.diag("location-trusted", "--location-trusted (send credentials to other hosts on redirect) cannot be expressed with requests; credentials are stripped on cross-host redirects", "warning", scalar["location-trusted"].position)
        if follow and explicit and method.is_literal and method.text.upper() not in ("GET", "HEAD"):
            self.diag("redirect-method", f"-X {method.text} with -L: curl re-sends {method.text} on every redirect, while HTTP clients switch POST to GET after 301/302/303", "warning", method_opt.position if method_opt else None)
        max_redirs = self.number(scalar["max-redirs"], integer=True, minimum=-1) if "max-redirs" in scalar else None
        if max_redirs is not None and max_redirs.value is not None and max_redirs.value < 0:
            self.diag("max-redirs-unlimited", "--max-redirs -1 (unlimited) is approximated with a very large limit", "warning", scalar["max-redirs"].position)
        if max_redirs is not None and not follow:
            self.diag("max-redirs-unused", "--max-redirs has no effect without -L/--location", "info", scalar["max-redirs"].position)
        if follow and body is not None and any(n in scalar for n in ("post301", "post302", "post303")):
            self.diag("post-redirect-method", "--post301/--post302/--post303 keep the POST method on redirect; requests always converts it to GET", "warning")

        timeout_total = self.number(scalar["max-time"]) if "max-time" in scalar else None
        timeout_connect = self.number(scalar["connect-timeout"]) if "connect-timeout" in scalar else None
        if timeout_total is not None and timeout_total.value == 0:
            self.diag("timeout-zero", "--max-time 0 means no time limit in curl; no timeout is set", "info", scalar["max-time"].position)
        elif timeout_total is not None:
            self.diag("timeout-semantics", "the timeout is applied per connect/read phase by most HTTP clients, not to the whole transfer like curl --max-time", "info", scalar["max-time"].position)
        if timeout_connect is not None and timeout_connect.value == 0:
            self.diag("timeout-zero", "--connect-timeout 0 selects curl's default connect timeout; no explicit connect timeout is set", "info", scalar["connect-timeout"].position)

        verify, ca_path, cert, key = self.build_tls(opts, scalar)
        proxy = self.build_proxy(opts, scalar)
        compressed = "compressed" in scalar and not scalar["compressed"].negated
        http_version = self.http_version(opts)
        output = self.build_output(opts, scalar, url)
        path_as_is = "path-as-is" in scalar
        globoff = "globoff" in scalar
        if parsed.urls and not url.is_literal:
            self.diag("unresolved-url", "the URL contains shell expressions that must be resolved manually", "manual")

        merged = self.merge_headers(headers)

        ir = RequestIR(
            source=self.source,
            options=list(opts),
            method=method,
            method_explicit=explicit,
            url=url,
            url_original=url_original,
            extra_urls=extra,
            query=query,
            url_chunks=residual[1] if residual else [],
            url_query_sep=residual[0] if residual else "?",
            url_fragment=residual[2] if residual else None,
            headers=headers,
            merged_headers=merged,
            cookies=cookies,
            auth=auth,
            bearer=bearer,
            body=body,
            follow_redirects=follow,
            max_redirs=max_redirs,
            timeout_total=timeout_total,
            timeout_connect=timeout_connect,
            verify=verify,
            ca_path=ca_path,
            cert=cert,
            key=key,
            proxy=proxy,
            compressed=compressed,
            http_version=http_version,
            output=output,
            path_as_is=path_as_is,
            globoff=globoff,
            files=self.files,
            unsupported=self.unsupported,
            diagnostics=self.diagnostics,
            stdin_used=self.stdin_used,
        )
        if path_as_is and not ir.prepared_url_required:
            self.diag("path-as-is", "--path-as-is has no effect: the URL contains no dot segments", "info")
        elif ir.prepared_url_required:
            self.diag("path-as-is", "--path-as-is is emulated by overwriting the prepared request URL", "info")
        ir.validate()
        return ir

    def note_status(self, opt: ParsedOption) -> None:
        spec = opt.spec
        if spec.status == "unsupported":
            reason = self.unsupported_reason(spec.name)
            self.unsupported.append(UnsupportedOption(spec.name, opt.spelling, opt.value, reason))
            self.diag("unsupported-option", f"{opt.spelling}: {reason}", "warning", opt.position)
        elif spec.status == "ignored" and spec.name not in ("silent", "show-error"):
            self.diag("ignored-option", f"{opt.spelling} does not change the request and was ignored", "info", opt.position)
        elif spec.name in ("netrc", "netrc-optional"):
            self.diag("netrc", f"{opt.spelling}: the generated client uses its own .netrc rules (requests always reads ~/.netrc when no credentials are given; httpx/aiohttp/urllib may not)", "warning", opt.position)
        elif spec.name in ("silent", "show-error"):
            self.diag("ignored-option", f"{opt.spelling} only affects curl's console output", "info", opt.position)
        if spec.name == "verbose":
            self.diag("verbose", "-v/--verbose has no requests equivalent; enable http.client debug output manually if needed", "info", opt.position)
        if opt.via_equals:
            self.diag("equals-syntax", f"{opt.spelling}=value is not accepted by curl itself; it was parsed as {opt.spelling} value", "warning", opt.position)

    @staticmethod
    def unsupported_reason(name: str) -> str:
        reasons = {
            "negotiate": "SPNEGO/Kerberos authentication is not available in requests",
            "aws-sigv4": "AWS SigV4 signing needs requests-aws4auth or botocore",
            "pass": "private key passwords are not supported by requests",
            "ciphers": "cipher selection needs a custom HTTPAdapter",
            "tlsv1": "TLS version pinning needs a custom HTTPAdapter",
            "tlsv1.0": "TLS version pinning needs a custom HTTPAdapter",
            "tlsv1.1": "TLS version pinning needs a custom HTTPAdapter",
            "tlsv1.2": "TLS version pinning needs a custom HTTPAdapter",
            "tlsv1.3": "TLS version pinning needs a custom HTTPAdapter",
            "tls-max": "TLS version pinning needs a custom HTTPAdapter",
            "proxy-insecure": "requests cannot disable verification of the proxy certificate separately",
            "raw": "requests always decodes content/transfer encodings",
            "http1.0": "requests always speaks HTTP/1.1",
            "http2": "requests only speaks HTTP/1.1; use httpx or hyper-h2 for HTTP/2",
            "http2-prior-knowledge": "requests only speaks HTTP/1.1; use httpx(http2=True)",
            "http3": "requests does not support HTTP/3",
            "http3-only": "requests does not support HTTP/3",
            "resolve": "custom DNS resolution needs a custom HTTPAdapter or a hosts entry",
            "connect-to": "connection redirection needs a custom HTTPAdapter",
            "interface": "binding to a network interface needs a custom HTTPAdapter",
            "local-port": "binding a local port needs a custom HTTPAdapter",
            "limit-rate": "transfer rate limiting is not available in requests",
            "max-filesize": "check the Content-Length header manually",
            "retry": "use urllib3 Retry through a custom HTTPAdapter",
            "config": "config files are not read by the converter; inline their options",
            "post301": "requests/httpx/aiohttp always change POST to GET after 301; handle redirects manually (allow_redirects=False and a loop)",
            "post302": "requests/httpx/aiohttp always change POST to GET after 302; handle redirects manually (allow_redirects=False and a loop)",
            "post303": "requests/httpx/aiohttp always change POST to GET after 303; handle redirects manually (allow_redirects=False and a loop)",
            "netrc-file": "a custom .netrc location cannot be selected per request",
            "proxy-cacert": "the proxy certificate cannot be verified separately",
            "proxy-cert": "proxy client certificates are not supported",
            "proxy-key": "proxy client certificates are not supported",
            "proxy-header": "headers for the proxy CONNECT request are not supported",
            "proxy-digest": "only basic proxy authentication (credentials in the proxy URL) is supported",
            "proxy-ntlm": "only basic proxy authentication (credentials in the proxy URL) is supported",
            "proxy-negotiate": "only basic proxy authentication (credentials in the proxy URL) is supported",
            "proxy-anyauth": "only basic proxy authentication (credentials in the proxy URL) is supported",
            "pinnedpubkey": "public key pinning needs a custom SSL context or adapter; the connection is NOT pinned",
            "crlfile": "certificate revocation lists are not checked",
            "cert-status": "OCSP stapling is not enforced",
            "tls13-ciphers": "cipher selection needs a custom SSL context",
            "unix-socket": "Unix domain sockets need a custom transport/adapter",
            "abstract-unix-socket": "Unix domain sockets need a custom transport/adapter",
            "request-target": "the request-target of the request line cannot be overridden",
            "dns-servers": "custom DNS servers need a custom resolver",
            "doh-url": "DNS-over-HTTPS needs a custom resolver",
            "haproxy-protocol": "the PROXY protocol header cannot be sent",
            "proto": "protocol restrictions are not enforced (only http/https URLs are converted)",
            "proto-redir": "redirect protocol restrictions are not enforced",
            "hsts": "HSTS upgrades are not performed",
            "alt-svc": "Alt-Svc is not honoured",
            "speed-limit": "slow-transfer aborts are not available",
            "speed-time": "slow-transfer aborts are not available",
            "time-cond": "add an If-Modified-Since/If-Unmodified-Since header manually",
            "remote-time": "the downloaded file's modification time is not set",
            "remote-header-name": "the output file name is not taken from Content-Disposition",
            "ignore-content-length": "the client always trusts Content-Length",
        }
        return reasons.get(name, "no equivalent in requests")

    def note_context(self, parsed: ParsedCommand) -> None:
        for assignment in parsed.assignments:
            self.diag("env-assignment", f"environment assignment {assignment.text.split('=', 1)[0]}=... before curl is not applied", "warning")
        for red in parsed.redirects:
            target = red.target.text if red.target else ""
            self.diag("shell-redirect", f"shell redirection '{red.operator} {target}' is not converted (use -o for output files)", "warning", red.start)
        if parsed.piped_to_next:
            self.diag("pipe-out", "curl output is piped into another command; only the request is converted", "warning")
        if parsed.piped_from_previous:
            self.diag("pipe-in", "curl input comes from a pipe; options reading '-' use sys.stdin in the generated code", "warning")

    def collect_urls(self) -> list[Word]:
        entries: list[tuple[int, Word]] = [(pos, w) for w, pos in self.parsed.urls]
        for opt in self.parsed.options:
            if opt.name == "url" and opt.value is not None:
                entries.append((opt.position, opt.value))
        entries.sort(key=lambda item: item[0])
        urls = [w for _, w in entries if w]
        if not urls:
            raise SemanticError("no URL found in the curl command")
        return urls

    def prepare_url(self, url: Word) -> tuple[Word, Word | None, Word | None]:
        scheme = _scheme_of(url)
        if scheme is None:
            self.diag("unresolved-scheme", "the URL starts with a shell expression; its scheme could not be checked", "manual")
        elif scheme == "":
            url = Word.literal("http://").concat(url)
            self.diag("url-scheme", "URL has no scheme; curl defaults to http://, so http:// was added", "info")
        elif scheme not in _HTTP_SCHEMES:
            raise UnsupportedFeatureError(f"URL scheme {scheme}:// cannot be requested with requests (only http and https)", None, self.source)
        split = _split_userinfo(url)
        if split is not None:
            clean, user, password = split
            return clean, _decode_word(user) if user is not None else None, _decode_word(password) if password is not None else None
        return url, None, None

    def append_upload_name(self, url: Word, path: Word) -> Word:
        if not url.is_literal or not path.is_literal:
            return url
        text = url.text
        cut = len(text)
        for ch in "?#":
            at = text.find(ch)
            if at != -1:
                cut = min(cut, at)
        head, tail = text[:cut], text[cut:]
        authority_start = head.find("://") + 3
        slash = head.find("/", authority_start)
        path_part = head[slash:] if slash != -1 else ""
        if path_part and not path_part.endswith("/"):
            return url
        name = basename_of(path.text)
        if not name:
            return url
        self.diag("upload-filename", f"the URL has no file name, so curl appends the uploaded file name ({name})", "info")
        return Word.literal(head + ("" if path_part else "/") + name + tail)

    def apply_query(self, url: Word, chunks: list[Chunk]) -> Word:
        if not chunks:
            return url
        base, frag = url.partition("#")
        has_query = base.find_literal("?") is not None
        sep = "&" if has_query else "?"
        if has_query and base.endswith("?"):
            sep = ""
        if has_query and base.endswith("&"):
            sep = ""
        joined: list[Chunk] = []
        for i, chunk in enumerate(chunks):
            if i:
                joined.append(TextChunk(Word.literal("&")))
            joined.append(chunk)
        text_only = all(isinstance(c, TextChunk) for c in joined)
        if text_only:
            out = base.concat(Word.literal(sep))
            for c in joined:
                assert isinstance(c, TextChunk)
                piece = c.word
                if c.encoded:
                    piece = piece.map_literals(curl_urlencode) if piece.is_literal else piece
                out = out.concat(c.prefix).concat(piece)
            if not all(c.word.is_literal for c in joined if isinstance(c, TextChunk)):
                self.diag("query-expression", "query data contains shell expressions evaluated at runtime", "manual")
            if frag is not None:
                out = out.concat(Word.literal("#")).concat(frag)
            return out
        self.pending_url_chunks = (sep, joined, frag)
        return base

    @staticmethod
    def parse_query(url: Word) -> list[tuple[str, str | None]]:
        if not url.is_literal:
            return []
        text = url.text.split("#", 1)[0]
        if "?" not in text:
            return []
        query = text.split("?", 1)[1]
        out: list[tuple[str, str | None]] = []
        for piece in query.split("&"):
            if not piece:
                continue
            if "=" in piece:
                k, v = piece.split("=", 1)
                out.append((unquote_plus(k), unquote_plus(v)))
            else:
                out.append((unquote_plus(piece), None))
        return out

    def collect_headers(self, opts: Sequence[ParsedOption]) -> list[HeaderEntry]:
        headers: list[HeaderEntry] = []
        for opt in opts:
            if opt.name != "header" or opt.value is None:
                continue
            value = opt.value
            if value.startswith("@"):
                self.file(value.strip_prefix(1), "header-file")
                self.diag("header-file", f"{opt.spelling} {value.text}: reading headers from a file is not supported; add them to the headers dict manually", "manual", opt.position)
                continue
            name, rest = value.partition(":")
            if rest is None and not value.is_literal and not value.endswith(";"):
                self.diag("header-expression", f"header {value.text!r} is a shell expression whose name cannot be known; add it to the headers dict manually", "manual", opt.position)
                continue
            if rest is None:
                if value.endswith(";"):
                    name = _word_strip(_drop_last_char(value))
                    headers.append(HeaderEntry(name, Word.literal(""), "empty", "header", opt.position))
                else:
                    self.diag("header-ignored", f"header {value.text!r} has no ':' and is ignored by curl", "warning", opt.position)
                continue
            name = _word_strip(name)
            if not name:
                self.diag("header-ignored", f"header {value.text!r} has an empty name and is ignored", "warning", opt.position)
                continue
            rest = _word_strip(rest)
            if not rest:
                headers.append(HeaderEntry(name, None, "remove", "header", opt.position))
            else:
                headers.append(HeaderEntry(name, rest, "value", "header", opt.position))
        return headers

    def has_header(self, headers: Sequence[HeaderEntry], name: str) -> bool:
        return any(h.name.text.lower() == name and h.mode != "remove" for h in headers)

    def header_value(self, headers: Sequence[HeaderEntry], name: str) -> str | None:
        found = None
        for h in headers:
            if h.name.text.lower() == name and h.value is not None:
                found = h.value.text
        return found

    def derive_headers(self, opts: Sequence[ParsedOption], headers: list[HeaderEntry]) -> None:
        explicit = {h.name.text.lower() for h in headers if h.origin == "header"}
        derived: list[HeaderEntry] = []
        for opt in opts:
            if opt.value is None:
                continue
            name: str | None = None
            value: Word | None = None
            if opt.name == "user-agent":
                name, value = "User-Agent", opt.value
            elif opt.name == "referer":
                name = "Referer"
                value = opt.value
                if value.endswith(";auto"):
                    value = value.map_literals(lambda s: s[:-5] if s.endswith(";auto") else s)
                    self.diag("referer-auto", "-e URL;auto automatic referers on redirect are not reproduced", "warning", opt.position)
                elif value.find_literal(";auto") is not None:
                    self.diag("referer-auto", "-e ...;auto automatic referers on redirect are not reproduced", "warning", opt.position)
                if not value:
                    continue
            elif opt.name == "range":
                name = "Range"
                value = Word.literal("bytes=").concat(_word_strip(opt.value))
            if name is None or value is None:
                continue
            if name.lower() in explicit:
                self.diag("header-overridden", f"{opt.spelling} is overridden by an explicit {name} header", "warning", opt.position)
                continue
            derived = [d for d in derived if d.name.text.lower() != name.lower()]
            derived.append(HeaderEntry(Word.literal(name), value, "value", opt.spelling, opt.position))
        headers[0:0] = derived

    def pick_method(self, scalar: dict[str, ParsedOption], body: Body | None, get_mode: bool) -> tuple[Word, bool]:
        if "request" in scalar and scalar["request"].value is not None:
            return _word_strip(scalar["request"].value), True
        if "head" in scalar:
            return Word.literal("HEAD"), False
        if isinstance(body, UploadBody):
            return Word.literal("PUT"), False
        if body is not None:
            return Word.literal("POST"), False
        return Word.literal("GET"), False

    def build_body(
        self, opts: Sequence[ParsedOption], scalar: dict[str, ParsedOption], headers: list[HeaderEntry], get_mode: bool = False
    ) -> tuple[Body | None, list[HeaderEntry], list[Chunk]]:
        extra_headers: list[HeaderEntry] = []
        chunks: list[Chunk] = []
        binary = False
        json_flag = False
        form_fields: list[MultipartField] = []
        uploads: list[ParsedOption] = []
        url_query: list[Chunk] = []

        for opt in opts:
            if opt.value is None:
                continue
            value = opt.value
            if opt.name in ("data", "data-ascii"):
                chunks.append(self.data_chunk(value, strip=True, allow_file=True))
            elif opt.name == "data-binary":
                binary = True
                chunks.append(self.data_chunk(value, strip=False, allow_file=True))
            elif opt.name == "data-raw":
                chunks.append(TextChunk(value))
            elif opt.name == "json":
                json_flag = True
                chunks.append(self.data_chunk(value, strip=False, allow_file=True))
            elif opt.name == "data-urlencode":
                chunks.append(self.urlencode_chunk(value, opt))
            elif opt.name == "url-query":
                url_query.append(self.url_query_chunk(value, opt))
            elif opt.name == "form":
                form_fields.append(self.form_field(value, opt, string_only=False))
            elif opt.name == "form-string":
                form_fields.append(self.form_field(value, opt, string_only=True))
            elif opt.name == "upload-file":
                uploads.append(opt)

        for chunk in chunks:
            if isinstance(chunk, FileChunk):
                self.file(chunk.path, "data")

        content_type = self.header_value(headers, "content-type")

        if form_fields:
            if content_type is not None:
                if content_type.lower().startswith("multipart/"):
                    self.diag("multipart-content-type", "the explicit multipart Content-Type header is dropped because requests generates its own boundary", "warning")
                    headers[:] = [h for h in headers if h.name.text.lower() != "content-type"]
                else:
                    self.diag("multipart-content-type", f"Content-Type: {content_type} is kept but a multipart body is sent", "warning")
            return MultipartBody(form_fields), extra_headers, url_query

        if uploads:
            first = uploads[0]
            assert first.value is not None
            if len(uploads) > 1:
                self.diag("multiple-uploads", "several -T files given; only the first is converted", "warning", uploads[1].position)
            path = _word_strip(first.value)
            if path.is_literal and "{" in path.text:
                self.diag("upload-glob", "-T with {a,b} lists is a curl glob and is not expanded", "warning", first.position)
            stdin = path.is_literal and path.text == "-"
            self.file(None if stdin else path, "upload")
            return UploadBody(None if stdin else path), extra_headers, url_query

        if not chunks:
            return None, extra_headers, url_query

        joined: list[Chunk] = []
        for i, chunk in enumerate(chunks):
            if i:
                joined.append(TextChunk(Word.literal("&")))
            joined.append(chunk)
        merged: list[Chunk] = []
        for chunk in joined:
            if merged and isinstance(chunk, TextChunk) and isinstance(merged[-1], TextChunk) and not chunk.encoded and not merged[-1].encoded and not chunk.prefix and not merged[-1].prefix:
                prev = merged[-1]
                assert isinstance(prev, TextChunk)
                merged[-1] = TextChunk(prev.word.concat(chunk.word))
            else:
                merged.append(chunk)
        finalized: list[Chunk] = []
        for chunk in merged:
            if isinstance(chunk, TextChunk) and chunk.encoded and chunk.word.is_literal:
                chunk = TextChunk(chunk.prefix.concat(chunk.word.map_literals(curl_urlencode)))
            if isinstance(chunk, TextChunk) and not chunk.encoded and chunk.prefix:
                chunk = TextChunk(chunk.prefix.concat(chunk.word))
            if finalized and isinstance(chunk, TextChunk) and isinstance(finalized[-1], TextChunk) and not chunk.encoded and not finalized[-1].encoded:
                prev = finalized[-1]
                assert isinstance(prev, TextChunk)
                finalized[-1] = TextChunk(prev.word.concat(chunk.word))
            else:
                finalized.append(chunk)

        if get_mode:
            return None, extra_headers, finalized + url_query

        if json_flag:
            if not self.has_header(headers, "content-type"):
                extra_headers.append(HeaderEntry(Word.literal("Content-Type"), Word.literal("application/json"), "value", "json", None))
            if not self.has_header(headers, "accept"):
                extra_headers.append(HeaderEntry(Word.literal("Accept"), Word.literal("application/json"), "value", "json", None))
            content_type = self.header_value(headers + extra_headers, "content-type")

        only_text = len(finalized) == 1 and isinstance(finalized[0], TextChunk) and finalized[0].word.is_literal
        if only_text:
            assert isinstance(finalized[0], TextChunk)
            text = finalized[0].word.text
            if content_type is not None and _is_json_content_type(content_type) and not has_surrogates(text):
                ok, obj = parse_json_exact(text)
                if ok:
                    if json.dumps(obj) != text:
                        self.diag("json-reformatted", "the JSON body is re-serialized with json=; the exact bytes on the wire (spacing, key order already preserved) will differ from the original text", "info")
                    return JsonBody(obj, text), extra_headers, url_query
            plain_form = content_type is None or content_type.split(";", 1)[0].strip().lower() == "application/x-www-form-urlencoded"
            if plain_form and text and not has_surrogates(text):
                pairs = self.form_pairs(text)
                if pairs is not None:
                    return FormBody(pairs, text), extra_headers, url_query

        body = DataBody(finalized, binary=binary or any(isinstance(c, FileChunk) for c in finalized))
        if content_type is None and not json_flag:
            body.default_content_type = True
            extra_headers.append(HeaderEntry(Word.literal("Content-Type"), Word.literal("application/x-www-form-urlencoded"), "value", "curl-default", None))
        return body, extra_headers, url_query

    @staticmethod
    def form_pairs(text: str) -> list[tuple[str, str]] | None:
        if "&" not in text and "=" not in text:
            return None
        pairs: list[tuple[str, str]] = []
        for piece in text.split("&"):
            if "=" not in piece:
                return None
            k, v = piece.split("=", 1)
            if not k:
                return None
            pairs.append((unquote_plus(k), unquote_plus(v)))
        if urlencode(pairs) != text:
            return None
        return pairs

    def data_chunk(self, value: Word, strip: bool, allow_file: bool) -> Chunk:
        if allow_file and value.startswith("@"):
            path = value.strip_prefix(1)
            if path.is_literal and path.text == "-":
                self.stdin_used = True
                return FileChunk(None, strip)
            return FileChunk(path, strip)
        return TextChunk(value)

    def urlencode_chunk(self, value: Word, opt: ParsedOption) -> Chunk:
        eq = value.find_literal("=")
        at = value.find_literal("@")
        if eq is not None:
            name, content = value.partition("=")
            assert content is not None
            return TextChunk(content, encoded=True, prefix=name.concat(Word.literal("=")) if name else EMPTY)
        if at is not None:
            name, path = value.partition("@")
            assert path is not None
            prefix = name.concat(Word.literal("=")) if name else EMPTY
            if path.is_literal and path.text == "-":
                self.stdin_used = True
                return FileChunk(None, False, True, prefix)
            return FileChunk(path, False, True, prefix)
        return TextChunk(value, encoded=True)

    def url_query_chunk(self, value: Word, opt: ParsedOption) -> Chunk:
        if value.startswith("+"):
            return TextChunk(value.strip_prefix(1))
        chunk = self.urlencode_chunk(value, opt)
        if isinstance(chunk, FileChunk):
            self.file(chunk.path, "url-query")
        return chunk

    def form_field(self, value: Word, opt: ParsedOption, string_only: bool) -> MultipartField:
        name, content = value.partition("=")
        if content is None:
            raise SemanticError(f"illegal form field {value.text!r}: expected name=value", opt.position, self.source)
        if name.is_literal and (any(c in name.text for c in '"\r\n') or not name.text.isascii()):
            self.diag("multipart-name", f"form field name {name.text!r} contains quotes, newlines or non-ASCII characters; clients escape these differently from curl", "warning", opt.position)
        if string_only:
            return MultipartField(name, "text", value=content)
        if content.startswith("@") or content.startswith("<"):
            is_file = content.startswith("@")
            return self.file_field(name, content.strip_prefix(1), is_file, opt)
        parts = _word_split(content, ";")
        keep = len(parts)
        for i in range(1, len(parts)):
            if all(self.is_form_param(p) for p in parts[i:]):
                keep = i
                break
        text = _word_join(parts[:keep], ";")
        params = parts[keep:]
        field_ = MultipartField(name, "text", value=text)
        self.apply_form_params(field_, params, opt, allow_filename=False)
        return field_

    @staticmethod
    def is_form_param(part: Word) -> bool:
        stripped = _word_strip(part)
        if not stripped.segments or not isinstance(stripped.segments[0], Lit):
            return False
        head = stripped.segments[0].text
        return head.split("=", 1)[0] in ("type", "filename", "headers", "encoder") and "=" in head

    def file_field(self, name: Word, rest: Word, is_file: bool, opt: ParsedOption) -> MultipartField:
        path: Word
        params: list[Word]
        if rest.startswith('"'):
            body = rest.strip_prefix(1)
            first = body.segments[0] if body.segments else None
            if not isinstance(first, Lit):
                raise SemanticError("unterminated quote in form file name", opt.position, self.source)
            i = 0
            buf: list[str] = []
            text = first.text
            while i < len(text) and text[i] != '"':
                if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in '"\\':
                    buf.append(text[i + 1])
                    i += 2
                else:
                    buf.append(text[i])
                    i += 1
            if i >= len(text):
                raise SemanticError("unterminated quote in form file name", opt.position, self.source)
            path = Word.literal("".join(buf))
            tail = Word.of((Lit(text[i + 1 :]),) + body.segments[1:])
            params = _word_split(tail, ";")[1:] if tail else []
            if tail and not tail.startswith(";"):
                raise SemanticError("unexpected text after quoted form file name", opt.position, self.source)
        else:
            parts = _word_split(rest, ";")
            path = parts[0]
            params = parts[1:]
        if path.is_literal and "," in path.text and is_file:
            self.diag("form-multiple-files", f"{path.text!r}: comma-separated file lists (multipart/mixed) are not converted; the whole value is used as one path", "warning", opt.position)
        stdin = path.is_literal and path.text == "-"
        field_ = MultipartField(name, "file" if is_file else "text-file", path=None if stdin else path)
        self.file(None if stdin else path, "form")
        if is_file and not stdin:
            if path.is_literal:
                field_.filename = Word.literal(basename_of(path.text))
                field_.content_type = Word.literal(curl_mime_type(path.text))
            else:
                field_.derive_filename = True
                field_.content_type = Word.literal("application/octet-stream")
                self.diag("form-expression-path", "the form file path is a shell expression; filename and content type are derived at runtime", "manual", opt.position)
        elif is_file and stdin:
            field_.content_type = Word.literal("application/octet-stream")
        self.apply_form_params(field_, params, opt, allow_filename=True)
        return field_

    def apply_form_params(self, field_: MultipartField, params: list[Word], opt: ParsedOption, allow_filename: bool) -> None:
        for raw in params:
            param = _word_strip(raw)
            if not param:
                continue
            key, val = param.partition("=")
            if val is None:
                self.diag("form-param", f"unknown form parameter {param.text!r} ignored", "warning", opt.position)
                continue
            if val.startswith('"') and val.endswith('"') and len(val) >= 2:
                val = val.strip_prefix(1).map_literals(lambda s: s[:-1] if s.endswith('"') else s)
            k = key.text
            if k == "type":
                field_.content_type = val
            elif k == "filename":
                field_.filename = val
                field_.derive_filename = False
            elif k == "headers":
                if val.startswith("@"):
                    self.diag("form-headers-file", "headers=@file in -F is not supported", "manual", opt.position)
                    continue
                hname, hval = val.partition(":")
                if hval is None:
                    self.diag("form-param", f"form header {val.text!r} has no ':' and is ignored", "warning", opt.position)
                else:
                    field_.headers.append((_word_strip(hname), _word_strip(hval)))
            elif k == "encoder":
                self.diag("form-encoder", "the ;encoder= form parameter has no requests equivalent", "warning", opt.position)
            else:
                self.diag("form-param", f"unknown form parameter {k!r} ignored", "warning", opt.position)

    def build_cookies(self, opts: Sequence[ParsedOption], headers: list[HeaderEntry]) -> CookieSpec:
        spec = CookieSpec()
        strings: list[Word] = []
        if any(o.name == "junk-session-cookies" for o in opts):
            spec.junk_session = True
        for opt in opts:
            if opt.name == "cookie" and opt.value is not None:
                value = opt.value
                if not value:
                    continue
                if value.find_literal("=") is None and value.is_literal:
                    spec.files.append(value)
                    self.file(value, "cookie")
                else:
                    strings.append(value)
            elif opt.name == "cookie-jar" and opt.value is not None:
                if opt.value.is_literal and opt.value.text == "-":
                    self.diag("cookie-jar-stdout", "-c - (write cookies to stdout) is not converted", "warning", opt.position)
                else:
                    spec.jar_out = opt.value
                    self.file(opt.value, "cookie-jar")
        if spec.junk_session and not spec.files:
            self.diag("junk-session-cookies", "-j has no effect without a cookie file given to -b", "info")
        if not strings:
            return spec
        if self.has_header(headers, "cookie"):
            self.diag("cookie-overridden", "an explicit Cookie header is present; curl ignores -b/--cookie strings in that case", "warning")
            return spec
        joined = _word_join(strings, "; ")
        pairs = self.cookie_pairs(joined)
        if pairs is not None:
            spec.pairs = pairs
        else:
            spec.header = joined
            self.diag("cookie-verbatim", "the cookie string is not a clean unique name=value list; it is sent verbatim as a Cookie header", "info")
        return spec

    @staticmethod
    def cookie_pairs(joined: Word) -> list[tuple[Word, Word]] | None:
        pairs: list[tuple[Word, Word]] = []
        names: set[str] = set()
        for index, part in enumerate(_word_split(joined, ";")):
            if index:
                part = Word.of(part.segments[:1]).map_literals(lambda t: t.lstrip(" ")).concat(Word.of(part.segments[1:])) if part.segments and isinstance(part.segments[0], Lit) else part
            if not part and len(pairs) == 0:
                return None
            name, value = part.partition("=")
            if value is None or not name.is_literal or not name or name.text != name.text.strip() or name.text in names:
                return None
            if not name.text.replace("-", "").replace("_", "").replace(".", "").isalnum() and not all(33 < ord(c) < 127 and c not in '()<>@,;:\\"/[]?={}' for c in name.text):
                return None
            names.add(name.text)
            pairs.append((name, value))
        canonical = _word_join([k.concat(Word.literal("=")).concat(v) for k, v in pairs], "; ")
        if canonical.text != joined.text:
            return None
        for _, v in pairs:
            if v.is_literal and any(c in v.text for c in ' ",;\\'):
                return None
        return pairs

    def build_auth(
        self,
        opts: Sequence[ParsedOption],
        scalar: dict[str, ParsedOption],
        headers: list[HeaderEntry],
        url_user: Word | None,
        url_password: Word | None,
    ) -> tuple[AuthSpec | None, Word | None]:
        scheme = "basic"
        for opt in opts:
            if opt.name in ("basic", "digest", "ntlm", "negotiate", "anyauth") and not opt.negated:
                scheme = opt.name
        bearer: Word | None = None
        header_auth = self.header_value(headers, "authorization")
        if header_auth is not None:
            kind, _, token = header_auth.partition(" ")
            if kind.lower() == "bearer" and token.strip():
                bearer = Word.literal(token.strip())
        if "oauth2-bearer" in scalar and scalar["oauth2-bearer"].value is not None:
            token = _word_strip(scalar["oauth2-bearer"].value)
            if header_auth is None:
                headers.append(HeaderEntry(Word.literal("Authorization"), Word.literal("Bearer ").concat(token), "value", "oauth2-bearer", scalar["oauth2-bearer"].position))
                bearer = token
            else:
                self.diag("header-overridden", "--oauth2-bearer is overridden by an explicit Authorization header", "warning", scalar["oauth2-bearer"].position)
        auth: AuthSpec | None = None
        if "user" in scalar and scalar["user"].value is not None:
            value = scalar["user"].value
            user, password = value.partition(":")
            auth = AuthSpec(scheme, user, password, password is None, "-u")
            if url_user is not None:
                self.diag("auth-overridden", "credentials embedded in the URL are overridden by -u", "info")
        elif url_user is not None:
            auth = AuthSpec(scheme, url_user, url_password, url_password is None, "url")
        if auth is None:
            if scheme in ("digest", "ntlm", "negotiate", "anyauth"):
                self.diag("auth-no-credentials", f"--{scheme} given without -u credentials", "warning")
            return None, bearer
        if auth.prompt:
            self.diag("password-prompt", "no password given; curl would prompt for it, the generated code uses getpass", "info")
        if header_auth is not None:
            self.diag("auth-overridden", "an explicit Authorization header is present; curl ignores -u credentials in that case", "warning")
            return None, bearer
        if scheme == "negotiate":
            self.diag("auth-unsupported", "--negotiate cannot be expressed with requests (needs requests-kerberos); no auth was generated", "manual")
            return None, bearer
        if scheme == "anyauth":
            self.diag("anyauth", "--anyauth makes curl probe the server for a scheme; basic auth is sent preemptively here, adjust if the server expects digest/NTLM", "manual")
            auth.scheme = "basic"
        if scheme == "ntlm":
            self.diag("ntlm", "NTLM needs the third-party requests_ntlm package", "warning")
        if scheme == "basic" and auth.user.is_literal and ":" in auth.user.text:
            self.diag("auth-colon", "a colon in the user name cannot be sent with basic auth", "warning")
        return auth, bearer

    def build_tls(self, opts: Sequence[ParsedOption], scalar: dict[str, ParsedOption]) -> tuple[bool, Word | None, Word | None, Word | None]:
        verify = True
        if "insecure" in scalar and not scalar["insecure"].negated:
            verify = False
        ca: Word | None = None
        if "cacert" in scalar and scalar["cacert"].value is not None:
            ca = scalar["cacert"].value
            self.file(ca, "cacert")
        if "capath" in scalar and scalar["capath"].value is not None:
            if ca is None:
                ca = scalar["capath"].value
            else:
                self.diag("capath-ignored", "--capath is ignored because --cacert is also given", "warning")
            self.file(scalar["capath"].value, "capath")
        if not verify and ca is not None:
            self.diag("insecure-ca", "-k disables verification, so the CA bundle option has no effect", "info")
            ca = None
        cert: Word | None = None
        key: Word | None = None
        if "cert" in scalar and scalar["cert"].value is not None:
            cert = scalar["cert"].value
            if cert.is_literal and ":" in cert.text and not (len(cert.text) > 2 and cert.text[1] == ":" and cert.text[2] in "\\/") and not cert.text.startswith("pkcs11:"):
                path, _, pw = cert.text.partition(":")
                self.diag("cert-password", "--cert FILE:PASSWORD passwords are not supported by requests; the password was dropped", "warning")
                cert = Word.literal(path)
            self.file(cert, "cert")
        cert_type = scalar["cert-type"].value.text.upper() if "cert-type" in scalar and scalar["cert-type"].value is not None else "PEM"
        if cert is not None and (cert_type != "PEM" or (cert.is_literal and cert.text.lower().endswith((".p12", ".pfx")))):
            self.diag("cert-format", f"client certificate type {cert_type} / PKCS#12 files are not supported by requests; convert to PEM first", "manual")
        if "key" in scalar and scalar["key"].value is not None:
            key = scalar["key"].value
            self.file(key, "key")
        if key is not None and cert is None:
            self.diag("key-without-cert", "--key given without --cert; ignored", "warning")
            key = None
        return verify, ca, cert, key

    def build_proxy(self, opts: Sequence[ParsedOption], scalar: dict[str, ParsedOption]) -> ProxySpec | None:
        chosen: ParsedOption | None = None
        for opt in opts:
            if opt.name in ("proxy", "socks4", "socks4a", "socks5", "socks5-hostname") and opt.value is not None:
                chosen = opt
        spec: ProxySpec | None = None
        if chosen is not None and chosen.value is not None:
            raw = _word_strip(chosen.value)
            if not raw:
                spec = ProxySpec(None, disabled=True)
            else:
                prefix = {"socks4": "socks4://", "socks4a": "socks4a://", "socks5": "socks5://", "socks5-hostname": "socks5h://"}.get(chosen.name)
                url = raw
                if prefix is not None:
                    url = Word.literal(prefix).concat(raw)
                elif _scheme_of(raw) == "":
                    url = Word.literal("http://").concat(raw)
                scheme = _scheme_of(url)
                if scheme and scheme.startswith("socks"):
                    self.diag("socks-proxy", "SOCKS proxies need the PySocks extra: pip install 'requests[socks]'", "warning", chosen.position)
                elif scheme and scheme not in _HTTP_SCHEMES:
                    self.diag("proxy-scheme", f"proxy scheme {scheme}:// is not supported by requests", "warning", chosen.position)
                spec = ProxySpec(url)
        if "proxy-user" in scalar and scalar["proxy-user"].value is not None:
            if spec is None or spec.url is None:
                self.diag("proxy-user-orphan", "--proxy-user given without --proxy; ignored", "warning")
            else:
                spec.url = self.inject_proxy_auth(spec.url, scalar["proxy-user"].value)
        if "noproxy" in scalar and scalar["noproxy"].value is not None:
            hosts = [h.strip() for h in scalar["noproxy"].value.text.split(",") if h.strip()]
            if hosts == ["*"]:
                spec = ProxySpec(None, disabled=True)
            else:
                if spec is None:
                    spec = ProxySpec(None, disabled=False)
                spec.no_proxy = hosts
                self.diag("noproxy", "--noproxy host lists cannot be expressed per request; set the NO_PROXY environment variable or filter the hosts in code", "warning", scalar["noproxy"].position)
        return spec

    def inject_proxy_auth(self, url: Word, credentials: Word) -> Word:
        user, password = credentials.partition(":")
        if password is None:
            self.diag("proxy-password-prompt", "--proxy-user without a password: curl would prompt; none was added", "warning")
            password = EMPTY
        scheme = _scheme_of(url) or ""
        head = url.segments[0]
        if not isinstance(head, Lit):
            return url
        after = len(scheme) + 3
        encoded_user = user.map_literals(curl_urlencode)
        encoded_pass = password.map_literals(curl_urlencode)
        if not (user.is_literal and password.is_literal):
            self.diag("proxy-credentials-expression", "proxy credentials contain shell expressions and are not percent-encoded", "manual")
        prefix = Word.literal(head.text[:after]).concat(encoded_user).concat(Word.literal(":")).concat(encoded_pass).concat(Word.literal("@"))
        rest = Word.of((Lit(head.text[after:]),) + url.segments[1:])
        return prefix.concat(rest)

    def http_version(self, opts: Sequence[ParsedOption]) -> str | None:
        version = None
        mapping = {"http1.0": "1.0", "http1.1": "1.1", "http2": "2", "http2-prior-knowledge": "2-prior", "http3": "3", "http3-only": "3-only"}
        for opt in opts:
            if opt.name in mapping:
                version = mapping[opt.name]
        return version

    def build_output(self, opts: Sequence[ParsedOption], scalar: dict[str, ParsedOption], url: Word) -> OutputSpec:
        out = OutputSpec()
        slots: list[tuple[ParsedOption, Word | None]] = []
        for opt in opts:
            if opt.name == "output" and opt.value is not None:
                if not opt.value:
                    raise SemanticError("-o/--output needs a file name, got an empty string", opt.position, self.source)
                slots.append((opt, opt.value))
            elif opt.name == "remote-name":
                slots.append((opt, None))
        remote_all = scalar.get("remote-name-all")
        if len(slots) > self.origin_count and self.url_index == 0:
            self.diag("multiple-outputs", f"{len(slots)} -o/-O options but only {self.origin_count} URL(s); the extra ones are unused", "info")
        slot = slots[self.origin_index] if self.origin_index < len(slots) else None
        if slot is not None:
            opt, v = slot
            if v is None:
                out.targets.append(self.remote_target(url, opt))
            else:
                v = self.apply_glob_refs(v)
                if v.is_literal and v.text == "-":
                    out.targets.append(OutputTarget("stdout", None))
                elif v.is_literal and v.text in ("/dev/null", "NUL", "nul"):
                    out.targets.append(OutputTarget("null", None))
                else:
                    out.targets.append(OutputTarget("file", v))
                    self.file(v, "output")
        elif remote_all is not None:
            out.targets.append(self.remote_target(url, remote_all))
        if "include" in scalar or "head" in scalar:
            out.print_headers = True
        if out.print_headers and "include" in scalar and "location" in scalar and not scalar["location"].negated:
            self.diag("include-redirects", "-i with -L prints the headers of every redirect response in curl; only the final response is printed", "warning", scalar["include"].position)
        out.fail_with_body = "fail-with-body" in scalar
        out.fail = ("fail" in scalar and not scalar["fail"].negated) or out.fail_with_body
        out.create_dirs = "create-dirs" in scalar
        if "dump-header" in scalar and scalar["dump-header"].value is not None:
            dh = self.apply_glob_refs(scalar["dump-header"].value)
            out.dump_header = dh
            self.file(dh, "dump-header")
        if "write-out" in scalar and scalar["write-out"].value is not None:
            out.write_out = self.parse_write_out(scalar["write-out"])
        return out

    def apply_glob_refs(self, word: Word) -> Word:
        if not self.glob_matches or not word.is_literal:
            return word
        return Word.literal(substitute_glob_refs(word.text, self.glob_matches))

    def remote_target(self, url: Word, opt: ParsedOption) -> OutputTarget:
        if not url.is_literal:
            self.diag("remote-name-expression", "-O needs a literal URL to derive the file name; the generated code derives it at runtime", "manual", opt.position)
            return OutputTarget("remote", None)
        path = url.text.split("://", 1)[-1]
        path = path.split("#", 1)[0].split("?", 1)[0]
        slash = path.find("/")
        name = path[slash:].rsplit("/", 1)[-1] if slash != -1 else ""
        if not name:
            raise SemanticError("-O: the URL has no file name in its path (curl: 'Remote file name has no length')", opt.position, self.source)
        out = OutputTarget("file", Word.literal(name))
        self.file(out.path, "output")
        return out

    _WRITE_OUT_VARS = (
        "http_code",
        "response_code",
        "url_effective",
        "content_type",
        "time_total",
        "size_download",
        "num_redirects",
        "redirect_url",
        "method",
        "http_version",
        "scheme",
    )

    def parse_write_out(self, opt: ParsedOption) -> list[WriteOutPart] | None:
        assert opt.value is not None
        if not opt.value.is_literal:
            self.diag("write-out-expression", "-w contains shell expressions; it was not converted", "manual", opt.position)
            return None
        fmt = opt.value.text
        if fmt.startswith("@"):
            self.diag("write-out-file", "-w @file (format read from a file) is not converted", "manual", opt.position)
            return None
        parts: list[WriteOutPart] = []
        buf: list[str] = []
        i = 0

        def flush() -> None:
            if buf:
                parts.append(WriteOutPart("lit", "".join(buf)))
                buf.clear()

        while i < len(fmt):
            ch = fmt[i]
            if ch == "%" and fmt.startswith("%%", i):
                buf.append("%")
                i += 2
            elif ch == "%" and fmt.startswith("%header{", i) and fmt.find("}", i) != -1:
                end = fmt.find("}", i)
                flush()
                parts.append(WriteOutPart("header", fmt[i + 8 : end]))
                i = end + 1
            elif ch == "%" and fmt.startswith("%{", i) and fmt.find("}", i) != -1:
                end = fmt.find("}", i)
                name = fmt[i + 2 : end]
                if name in self._WRITE_OUT_VARS:
                    flush()
                    parts.append(WriteOutPart("var", name))
                elif name.startswith("header{") or name in ("stdout", "stderr"):
                    self.diag("write-out-variable", f"-w variable %{{{name}}} is not converted and was dropped", "warning", opt.position)
                else:
                    self.diag("write-out-variable", f"-w variable %{{{name}}} has no requests equivalent and was dropped", "warning", opt.position)
                i = end + 1
            elif ch == "\\" and i + 1 < len(fmt) and fmt[i + 1] in "nrt\\":
                buf.append({"n": "\n", "r": "\r", "t": "\t", "\\": "\\"}[fmt[i + 1]])
                i += 2
            else:
                buf.append(ch)
                i += 1
        flush()
        return parts

    def merge_headers(self, headers: list[HeaderEntry]) -> list[MergedHeader]:
        merged: list[MergedHeader] = []
        index: dict[str, int] = {}
        for h in headers:
            key = h.name.text.lower()
            if key not in index:
                index[key] = len(merged)
                merged.append(MergedHeader(h.name, None if h.mode == "remove" else h.value, [h.origin]))
                continue
            slot = merged[index[key]]
            slot.origins.append(h.origin)
            if h.mode == "remove":
                slot.value = None
                continue
            if slot.value is None:
                slot.value = h.value
                continue
            sep = "; " if key == "cookie" else ", "
            assert h.value is not None
            if slot.value.text != "" or h.value.text != "":
                slot.value = slot.value.concat(Word.literal(sep)).concat(h.value) if slot.value.text and h.value.text else (slot.value if slot.value.text else h.value)
            pass
        return merged


def analyze_command(parsed: ParsedCommand) -> list[RequestIR]:
    first = Analyzer(parsed)
    entries = first.url_entries({o.name: o for o in parsed.options})
    irs = [first.analyze(0)]
    for index in range(1, len(entries)):
        irs.append(Analyzer(parsed).analyze(index))
    for sub in parsed.additional:
        irs.extend(analyze_command(sub))
    return irs


@dataclass
class ConversionResult:
    ir: RequestIR
    code: str
    diagnostics: list[Diagnostic]
    irs: list[RequestIR] = field(default_factory=list)


def pystr(text: str) -> str:
    out = ['"']
    for ch in text:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\x{o:02x}")
        elif 0xD800 <= o <= 0xDFFF:
            out.append(f"\\u{o:04x}")
        elif ch == " " or ch.isprintable():
            out.append(ch)
        elif o <= 0xFF:
            out.append(f"\\x{o:02x}")
        elif o <= 0xFFFF:
            out.append(f"\\u{o:04x}")
        else:
            out.append(f"\\U{o:08x}")
    out.append('"')
    return "".join(out)


def pybytes(data: bytes) -> str:
    out = ['b"']
    for b in data:
        ch = chr(b)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif 0x20 <= b < 0x7F:
            out.append(ch)
        else:
            out.append(f"\\x{b:02x}")
    out.append('"')
    return "".join(out)


def py_literal(value: Any, indent: int = 0) -> str:
    pad = "    " * (indent + 1)
    end = "    " * indent
    if isinstance(value, dict):
        if not value:
            return "{}"
        body = "".join(f"{pad}{pystr(str(k))}: {py_literal(v, indent + 1)},\n" for k, v in value.items())
        return "{\n" + body + end + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        if all(not isinstance(v, (dict, list)) for v in value) and len(value) <= 6:
            flat = "[" + ", ".join(py_literal(v) for v in value) + "]"
            if len(flat) <= 72:
                return flat
        body = "".join(f"{pad}{py_literal(v, indent + 1)},\n" for v in value)
        return "[\n" + body + end + "]"
    if isinstance(value, str):
        return pystr(value)
    if value is True:
        return "True"
    if value is False:
        return "False"
    if value is None:
        return "None"
    return repr(value)


_METHOD_FUNCS = {"GET": "get", "POST": "post", "PUT": "put", "PATCH": "patch", "DELETE": "delete", "HEAD": "head", "OPTIONS": "options"}
_STRIP = '.replace(b"\\r", b"").replace(b"\\n", b"")'


def number_literal(num: Number) -> str:
    if num.value is None:
        return ""
    if float(num.value).is_integer():
        return str(int(num.value))
    return repr(float(num.value))


def collect_expressions(obj: Any, found: list[Expr] | None = None) -> list[Expr]:
    if found is None:
        found = []
    if isinstance(obj, Word):
        found.extend(obj.expressions)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            collect_expressions(item, found)
    elif isinstance(obj, dict):
        for item in obj.values():
            collect_expressions(item, found)
    elif hasattr(obj, "__dataclass_fields__") and not isinstance(obj, type):
        if isinstance(obj, (ParsedOption, Diagnostic)):
            return found
        for name in obj.__dataclass_fields__:
            if name in ("source", "options", "diagnostics", "headers", "url_original"):
                continue
            collect_expressions(getattr(obj, name), found)
    return found


def indent_block(lines: list[str], levels: int = 1) -> list[str]:
    pad = "    " * levels
    out: list[str] = []
    for line in lines:
        if "\n" in line:
            out.extend(pad + part if part else part for part in line.split("\n"))
        else:
            out.append(pad + line if line else line)
    return out


@dataclass
class Unit:
    lines: list[str]
    imports: set[str]
    uses_unresolved: bool = False
    helpers: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class RespExprs:
    status: str
    reason: str
    header_items: str
    body: str
    text: str
    url: str
    redirects: str | None
    version: str
    method: str
    header_get: Callable[[str], str]
    raise_lines: list[str]
    elapsed: str | None = None


THIRD_PARTY_MODULES = ("requests", "httpx", "aiohttp", "multidict", "requests_ntlm")


def _import_root(line: str) -> str:
    return line.split()[1].split(".")[0]


def assemble(units: Sequence[Unit], backend: "type[Backend]") -> str:
    imports: set[str] = set()
    for unit in units:
        imports |= unit.imports
    if backend.is_async:
        imports.add("import asyncio")
    stdlib = sorted(i for i in imports if _import_root(i) not in THIRD_PARTY_MODULES)
    third = sorted((i for i in imports if _import_root(i) in THIRD_PARTY_MODULES), key=lambda i: (not i.startswith("import "), i))
    head: list[str] = list(stdlib)
    if stdlib and third:
        head.append("")
    head.extend(third)
    helper_blocks: dict[str, list[str]] = {}
    for unit in units:
        for key, block in unit.helpers.items():
            helper_blocks.setdefault(key, block)
    body: list[str] = []
    for index, unit in enumerate(units):
        if index:
            body.append("")
        body.extend(unit.lines)
    if backend.is_async:
        body = ["async def main():"] + [("    " + line if line else line) for line in body] + ["", "", "asyncio.run(main())"]
    extras: list[list[str]] = []
    if any(u.uses_unresolved for u in units):
        extras.append(["def unresolved(expression):", '    raise NotImplementedError("resolve this shell expression manually: " + expression)'])
    extras.extend(helper_blocks[k] for k in sorted(helper_blocks))
    if extras:
        for block in extras:
            head.extend(["", ""] + block)
        head.extend(["", ""])
    elif backend.is_async:
        head.extend(["", ""])
    else:
        head.append("")
    return "\n".join(head + body).rstrip("\n") + "\n"


class Backend:
    name = "base"
    supports_duplicate_headers = False
    description = ""
    packages: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    is_async = False
    default_headers_note = "the client adds its own default headers where curl would send User-Agent and Accept: */*"
    third_party_install = ""

    def check(self) -> list[Diagnostic]:
        return []

    def needs_body(self) -> bool:
        out = self.ir.output
        target = out.targets[0] if out.targets else None
        if target is not None and target.kind in ("file", "remote", "stdout"):
            return True
        if target is None and out.print_headers and not (self.ir.method.is_literal and self.ir.method.text.upper() == "HEAD"):
            return True
        write_out = out.write_out
        return bool(write_out) and any(p.kind == "var" and p.value == "size_download" for p in write_out)

    def status_expr(self, R: "RespExprs") -> str:
        return f'{R.version} + " " + str({R.status}) + " " + ({R.reason} or "")'

    def header_dump_lines(self, R: "RespExprs", sink: str, binary: bool) -> list[str]:
        crlf = '"\\r\\n"'
        if binary:
            return [
                f"{sink}.write(({self.status_expr(R)} + {crlf}).encode())",
                f"for name, value in {R.header_items}:",
                f"    {sink}.write((name + \": \" + value + {crlf}).encode())",
                f'{sink}.write(b"\\r\\n")',
            ]
        return [
            f"{sink}.write({self.status_expr(R)} + {crlf})",
            f"for name, value in {R.header_items}:",
            f"    {sink}.write(name + \": \" + value + {crlf})",
            f"{sink}.write({crlf})",
        ]

    def print_header_lines(self, R: "RespExprs") -> list[str]:
        return [
            f"print({self.status_expr(R)})",
            f"for name, value in {R.header_items}:",
            '    print(name + ": " + value)',
            "print()",
        ]

    def write_out_expr(self, R: "RespExprs", part: WriteOutPart) -> str:
        if part.kind == "lit":
            return pystr(part.value)
        if part.kind == "header":
            return R.header_get(pystr(part.value))
        mapping = {
            "http_code": f"str({R.status})",
            "response_code": f"str({R.status})",
            "url_effective": R.url,
            "content_type": R.header_get('"Content-Type"'),
            "time_total": (f'"%.6f" % {R.elapsed}' if R.elapsed else '"%.6f" % (time.monotonic() - started)'),
            "size_download": f"str(len({R.body}))",
            "num_redirects": f"str({R.redirects})" if R.redirects else '""',
            "redirect_url": R.header_get('"Location"'),
            "method": R.method,
            "http_version": f'{R.version}.replace("HTTP/", "")',
            "scheme": f'{R.url}.split(":", 1)[0]',
        }
        if part.value == "time_total" and R.elapsed is None:
            self.imports.add("import time")
        return mapping[part.value]

    def write_out_line(self, R: "RespExprs", parts: list[WriteOutPart]) -> str:
        pieces = [self.write_out_expr(R, p) for p in parts]
        if not pieces:
            return 'print("", end="")'
        return f'print({" + ".join(pieces)}, end="")'

    def output_actions(self, R: "RespExprs") -> list[str]:
        ir = self.ir
        out = ir.output
        lines: list[str] = []
        if ir.cookies.jar_out is not None and self.cookie_save_line():
            lines.append(self.cookie_save_line())
        dump = out.dump_header
        if dump is not None and dump.is_literal and dump.text == "-":
            lines.extend(self.print_header_lines(R))
        elif dump is not None and not (dump.is_literal and dump.text in ("/dev/null", "NUL", "nul")):
            lines.append(f'with open({self.word_expr(dump)}, "w") as dump:')
            lines.extend("    " + l for l in self.header_dump_lines(R, "dump", False))
        if out.fail and not out.fail_with_body:
            if out.write_out is not None:
                lines.append(self.write_out_line(R, out.write_out))
            lines.extend(R.raise_lines)
        target = out.targets[0] if out.targets else None
        if target is not None and target.kind == "null":
            pass
        elif target is not None and target.kind in ("file", "remote"):
            if target.kind == "remote":
                self.imports.add("import os")
                self.imports.add("from urllib.parse import urlparse")
                path_expr = f"os.path.basename(urlparse({R.url}).path)"
            else:
                assert target.path is not None
                path_expr = self.word_expr(target.path)
            if out.create_dirs:
                self.imports.add("import os")
                lines.append(f'os.makedirs(os.path.dirname({path_expr}) or ".", exist_ok=True)')
            lines.append(f'with open({path_expr}, "wb") as output:')
            if out.print_headers:
                lines.extend("    " + l for l in self.header_dump_lines(R, "output", True))
            lines.append(f"    output.write({R.body})")
        elif target is not None and target.kind == "stdout":
            self.imports.add("import sys")
            if out.print_headers:
                lines.extend(self.print_header_lines(R))
            lines.append(f"sys.stdout.buffer.write({R.body})")
        elif out.print_headers:
            lines.extend(self.print_header_lines(R))
            if not (ir.method.is_literal and ir.method.text.upper() == "HEAD"):
                lines.append(f"print({R.text})")
        if out.write_out is not None and not (out.fail and not out.fail_with_body):
            lines.append(self.write_out_line(R, out.write_out))
        if out.fail_with_body:
            lines.extend(R.raise_lines)
        return lines

    def cookie_save_line(self) -> str:
        return ""

    def header_plan(self, drop_json: bool, drop_form: bool, merge: bool = True) -> tuple[list[tuple[str, str]], list[str]]:
        ir = self.ir
        body = ir.body

        def skip(key: str, value: Word) -> bool:
            if not value.is_literal:
                return False
            val = value.text.strip().lower()
            if drop_json and isinstance(body, JsonBody) and key == "content-type" and val == "application/json":
                return True
            if drop_form and isinstance(body, FormBody) and key == "content-type" and val == "application/x-www-form-urlencoded":
                return True
            return False

        removed = [m.name.text.lower() for m in ir.merged_headers if m.value is None]
        if merge:
            pairs = [(m.name, m.value) for m in ir.merged_headers if m.value is not None and not skip(m.name.text.lower(), m.value)]
            if ir.cookies.header is not None:
                pairs.append((Word.literal("Cookie"), ir.cookies.header))
            return [(self.word_expr(n), self.text_value(v)) for n, v in pairs], removed

        pairs = [(h.name, h.value) for h in ir.headers if h.mode != "remove" and h.value is not None and not skip(h.name.text.lower(), h.value)]
        if ir.cookies.header is not None:
            pairs.append((Word.literal("Cookie"), ir.cookies.header))
        return [(self.word_expr(n), self.text_value(v)) for n, v in pairs], removed

    def raw_body(self, defs: list[str], streams: list[tuple[str, str]], read_streams: bool) -> str | None:
        ir = self.ir
        body = ir.body
        if isinstance(body, FormBody):
            defs.extend(self.assign_literal("data", body.text, False, encode=not body.text.isascii()))
            return "data"
        if isinstance(body, UploadBody):
            if body.path is None:
                self.imports.add("import sys")
                defs.append("data = sys.stdin.buffer.read()") if read_streams else None
                return "data" if read_streams else "sys.stdin.buffer"
            path = self.word_expr(body.path)
            if read_streams:
                var = self.read_file_var(body.path)
                return var
            streams.append(("upload", path))
            return "upload"
        if isinstance(body, DataBody):
            chunks = body.chunks
            if len(chunks) == 1 and isinstance(chunks[0], FileChunk):
                only = chunks[0]
                if not only.strip_newlines and not only.encoded and not only.prefix:
                    if only.path is None:
                        self.imports.add("import sys")
                        if read_streams:
                            defs.append("data = sys.stdin.buffer.read()")
                            return "data"
                        return "sys.stdin.buffer"
                    if read_streams:
                        return self.read_file_var(only.path)
                    streams.append(("body_file", self.word_expr(only.path)))
                    return "body_file"
            literal = body.literal
            if literal is not None:
                text = literal.text
                as_bytes = has_surrogates(text)
                defs.extend(self.assign_literal("data", text, as_bytes, encode=not as_bytes and not text.isascii()))
                return "data"
            pieces = [self.chunk_bytes(c) for c in chunks]
            defs.append("data = " + " + ".join(pieces))
            return "data"
        return None

    def multipart_fields(self, streams: list[tuple[str, str]], read_streams: bool) -> list[dict[str, Any]]:
        ir = self.ir
        assert isinstance(ir.body, MultipartBody)
        fields: list[dict[str, Any]] = []
        handles = 0
        for f in ir.body.fields:
            entry: dict[str, Any] = {"name": self.word_expr(f.name), "kind": f.kind, "filename": None, "ctype": None, "headers": [], "value": None}
            if f.content_type is not None:
                entry["ctype"] = self.word_expr(f.content_type)
            entry["headers"] = [(self.word_expr(k), self.word_expr(v)) for k, v in f.headers]
            if f.filename is not None:
                entry["filename"] = self.text_value(f.filename)
            if f.kind == "text":
                assert f.value is not None
                entry["value"] = self.text_value(f.value)
            elif f.kind == "text-file":
                entry["value"] = self.read_file_var(f.path)
            else:
                if f.path is None:
                    self.imports.add("import sys")
                    entry["value"] = "sys.stdin.buffer.read()" if read_streams else "sys.stdin.buffer"
                elif read_streams:
                    entry["value"] = self.read_file_var(f.path)
                else:
                    handles += 1
                    var = f"file_{handles}"
                    streams.append((var, self.word_expr(f.path)))
                    entry["value"] = var
                if f.filename is None and f.derive_filename and f.path is not None:
                    self.imports.add("import os")
                    entry["filename"] = f"os.path.basename({self.word_expr(f.path)})"
            fields.append(entry)
        return fields

    def stream_header(self, streams: list[tuple[str, str]]) -> list[str]:
        if not streams:
            return []
        if len(streams) == 1:
            var, path = streams[0]
            return [f'with open({path}, "rb") as {var}:']
        lines = ["with ("]
        lines.extend(f'    open({path}, "rb") as {var},' for var, path in streams)
        lines.append("):")
        return lines

    def tls_lines(self) -> tuple[list[str], str | None]:
        ir = self.ir
        if ir.verify and ir.ca_path is None and ir.cert is None:
            return [], None
        self.imports.add("import ssl")
        lines: list[str] = []
        if not ir.verify:
            lines.append("context = ssl.create_default_context()")
            lines.append("context.check_hostname = False")
            lines.append("context.verify_mode = ssl.CERT_NONE")
        elif ir.ca_path is not None:
            ca = self.word_expr(ir.ca_path)
            kind = "capath" if ir.ca_path.is_literal and ir.ca_path.text.endswith("/") else "cafile"
            lines.append(f"context = ssl.create_default_context({kind}={ca})")
        else:
            lines.append("context = ssl.create_default_context()")
        if ir.cert is not None:
            key = f", {self.word_expr(ir.key)}" if ir.key is not None else ""
            lines.append(f"context.load_cert_chain({self.word_expr(ir.cert)}{key})")
        return lines, "context"

    def auth_password(self) -> tuple[str, str] | None:
        auth = self.ir.auth
        if auth is None:
            return None
        user = self.text_value(auth.user)
        if auth.prompt:
            self.imports.add("import getpass")
            return user, "getpass.getpass()"
        assert auth.password is not None
        return user, self.text_value(auth.password)

    def limit(self, message: str, severity: str = "warning") -> Diagnostic:
        return Diagnostic("backend-limit", f"[{self.name}] {message}", severity)

    def verify_expr(self) -> str | None:
        ir = self.ir
        if not ir.verify:
            return "False"
        if ir.ca_path is not None:
            return self.word_expr(ir.ca_path)
        return None

    def cert_expr(self) -> str | None:
        ir = self.ir
        if ir.cert is None:
            return None
        if ir.key is not None:
            return f"({self.word_expr(ir.cert)}, {self.word_expr(ir.key)})"
        return self.word_expr(ir.cert)

    def common_limits(self) -> list[Diagnostic]:
        ir = self.ir
        out: list[Diagnostic] = []
        if not self.supports_duplicate_headers:
            for name in duplicate_header_names(ir):
                out.append(Diagnostic("duplicate-header", f"header {name!r} appears more than once; the {self.name} backend cannot send duplicates, so the values were merged", "warning"))
        elif duplicate_header_names(ir):
            out.append(Diagnostic("duplicate-header", f"duplicate header(s) {', '.join(duplicate_header_names(ir))} are sent as a list of (name, value) pairs instead of a dict to preserve both", "info"))
        return out

    def __init__(self, ir: RequestIR) -> None:
        self.ir = ir
        self.imports: set[str] = set()
        self.uses_unresolved = False
        self.file_vars: dict[int, str] = {}
        self.pre: list[str] = []
        self.stdin_var: str | None = None
        self.read_count = 0
        self.stream_files: list[tuple[str, str]] = []

    def word_expr(self, word: Word) -> str:
        if not word.segments:
            return '""'
        pieces: list[str] = []
        for seg in word.segments:
            if isinstance(seg, Lit):
                pieces.append(pystr(seg.text))
            elif seg.kind == "tilde":
                self.imports.add("import os")
                pieces.append('os.path.expanduser("~")')
            elif seg.kind == "default" and seg.name:
                self.imports.add("import os")
                pieces.append(f"os.environ.get({pystr(seg.name)}, {pystr(seg.default or '')})")
            elif seg.kind == "default-colon" and seg.name:
                self.imports.add("import os")
                pieces.append(f"(os.environ.get({pystr(seg.name)}) or {pystr(seg.default or '')})")
            elif seg.is_simple_variable:
                self.imports.add("import os")
                pieces.append(f"os.environ[{pystr(seg.name or '')}]")
            else:
                self.uses_unresolved = True
                pieces.append(f"unresolved({pystr(seg.source)})")
        return " + ".join(pieces)

    def text_value(self, word: Word) -> str:
        if word.is_literal and has_surrogates(word.text):
            return pybytes(to_bytes(word.text))
        if word.is_literal and any(ord(c) > 0x7F for c in word.text):
            return f'{self.word_expr(word)}.encode("utf-8")'
        if not word.is_literal and any(isinstance(s, Lit) and any(ord(c) > 0x7F for c in s.text) for s in word.segments):
            return f'({self.word_expr(word)}).encode("utf-8")'
        return self.word_expr(word)

    def number_expr(self, num: Number) -> str:
        if num.value is None:
            return f"float({self.word_expr(num.word)})"
        return number_literal(num)

    def next_read_var(self) -> str:
        self.read_count += 1
        return "file_data" if self.read_count == 1 else f"file_data_{self.read_count}"

    def read_file_var(self, path: Word | None) -> str:
        if path is None:
            if self.stdin_var is None:
                self.imports.add("import sys")
                self.stdin_var = "stdin_data"
                self.pre.append("stdin_data = sys.stdin.buffer.read()")
            return self.stdin_var
        var = self.next_read_var()
        self.pre.append(f"with open({self.word_expr(path)}, \"rb\") as handle:")
        self.pre.append(f"    {var} = handle.read()")
        return var

    def chunk_bytes(self, chunk: Chunk) -> str:
        if isinstance(chunk, FileChunk):
            var = self.read_file_var(chunk.path)
            expr = var + (_STRIP if chunk.strip_newlines else "")
            if chunk.encoded:
                self.imports.add("from urllib.parse import quote")
                expr = f'quote({expr}, safe="").encode()'
            return self.prefix_bytes(chunk.prefix, expr)
        word = chunk.word
        if chunk.encoded:
            self.imports.add("from urllib.parse import quote")
            inner = f'quote({self.word_expr(word)}, safe="").encode()'
            return self.prefix_bytes(chunk.prefix, inner)
        if word.is_literal:
            return pybytes(to_bytes(chunk.prefix.concat(word).text))
        return f'({self.word_expr(chunk.prefix.concat(word))}).encode("utf-8")'

    def prefix_bytes(self, prefix: Word, expr: str) -> str:
        if not prefix:
            return expr
        return f"{pybytes(to_bytes(prefix.text))} + {expr}" if prefix.is_literal else f'({self.word_expr(prefix)}).encode("utf-8") + {expr}'

    def chunk_str(self, chunk: Chunk) -> str:
        if isinstance(chunk, FileChunk):
            var = self.read_file_var(chunk.path)
            raw = var + (_STRIP if chunk.strip_newlines else "")
            if chunk.encoded:
                self.imports.add("from urllib.parse import quote")
                expr = f'quote({raw}, safe="")'
            else:
                expr = f'{raw}.decode("utf-8")'
            return f"{self.word_expr(chunk.prefix)} + {expr}" if chunk.prefix else expr
        word = chunk.word
        if chunk.encoded:
            self.imports.add("from urllib.parse import quote")
            expr = f'quote({self.word_expr(word)}, safe="")'
            return f"{self.word_expr(chunk.prefix)} + {expr}" if chunk.prefix else expr
        return self.word_expr(chunk.prefix.concat(word))

    def url_expr(self) -> str:
        ir = self.ir
        expr = self.word_expr(ir.url)
        return expr

    def split_literal(self, expr_text: str, literal: str, as_bytes: bool) -> list[str]:
        step = 72
        pieces = []
        for i in range(0, len(literal), step):
            part = literal[i : i + step]
            pieces.append(pybytes(to_bytes(part)) if as_bytes else pystr(part))
        return pieces

    def assign_literal(self, name: str, text: str, as_bytes: bool, encode: bool) -> list[str]:
        if len(text) <= 120:
            value = pybytes(to_bytes(text)) if as_bytes else pystr(text)
            if encode:
                value += '.encode("utf-8")'
            return [f"{name} = {value}"]
        pieces = self.split_literal("", text, as_bytes)
        lines = [f"{name} = ("]
        lines.extend(f"    {p}" for p in pieces)
        lines.append(")" + ('.encode("utf-8")' if encode else ""))
        return lines

    def build_header_items(self) -> list[tuple[str, str]]:
        ir = self.ir
        items: list[tuple[str, str]] = []
        body = ir.body
        for m in ir.merged_headers:
            name = m.name.text.lower()
            if m.value is not None and m.value.is_literal:
                val = m.value.text.strip().lower()
                if isinstance(body, JsonBody) and name == "content-type" and val == "application/json":
                    continue
                if isinstance(body, FormBody) and name == "content-type" and val == "application/x-www-form-urlencoded":
                    continue
            key = self.word_expr(m.name)
            value = "None" if m.value is None else self.text_value(m.value)
            items.append((key, value))
        if ir.cookies.header is not None:
            items.append((pystr("Cookie"), self.text_value(ir.cookies.header)))
        return items

    def cookie_items(self) -> list[tuple[str, str]]:
        spec = self.ir.cookies
        if not spec.pairs:
            return []
        return [(self.word_expr(k), self.text_value(v)) for k, v in spec.pairs]

    def timeout_part(self, num: Number | None) -> str | None:
        if num is None or num.disabled:
            return None
        if num.value is None:
            return f"float({self.word_expr(num.word)}) or None"
        return number_literal(num)

    def timeout_expr(self) -> str | None:
        ir = self.ir
        total = self.timeout_part(ir.timeout_total)
        connect = self.timeout_part(ir.timeout_connect)
        if total is None and connect is None:
            return None
        if connect is None:
            return total
        if total is None:
            return f"({connect}, None)"
        return f"({connect}, {total})"

    def format_call(self, target: str, args: list[str], indent: str = "") -> list[str]:
        one = f"{indent}response = {target}({', '.join(args)})"
        if len(one) <= 88:
            return [one]
        out = [f"{indent}response = {target}("]
        out.extend(f"{indent}    {a}," for a in args)
        out.append(f"{indent})")
        return out

    def url_setup(self) -> tuple[list[str], str]:
        ir = self.ir
        base = self.word_expr(ir.url)
        if not ir.url_chunks:
            return [], base
        sep = ir.url_query_sep
        pieces = [self.chunk_str(c) for c in ir.url_chunks]
        joined = " + ".join(pieces)
        frag = ir.url_fragment
        expr = f"{base} + {pystr(sep)} + {joined}" if sep else f"{base} + {joined}"
        if frag is not None:
            expr += f' + "#" + {self.word_expr(frag)}'
        return [f"url = {expr}"], "url"

    def format_assign(self, name: str, target: str, args: list[str]) -> list[str]:
        one = f"{name} = {target}({', '.join(args)})"
        if len(one) <= 88:
            return [one]
        out = [f"{name} = {target}("]
        out.extend(f"    {a}," for a in args)
        out.append(")")
        return out


def duplicate_header_names(ir: RequestIR) -> list[str]:
    seen: dict[str, int] = {}
    names: dict[str, str] = {}
    for h in ir.headers:
        if h.mode == "remove":
            continue
        key = h.name.text.lower()
        seen[key] = seen.get(key, 0) + 1
        names.setdefault(key, h.name.text)
    return [names[k] for k, n in seen.items() if n > 1]


class RequestsBackend(Backend):
    name = "requests"
    description = "requests (synchronous, most widely used)"
    packages = ("requests",)
    supports_duplicate_headers = False
    default_headers_note = "requests adds its own default headers (User-Agent, Accept, Accept-Encoding, Connection) where curl would send User-Agent and Accept: */*"

    def auth_expr(self) -> str | None:
        auth = self.ir.auth
        if auth is None:
            return None
        user = self.auth_text(auth.user)
        if auth.prompt:
            self.imports.add("import getpass")
            password = "getpass.getpass()"
        else:
            assert auth.password is not None
            password = self.auth_text(auth.password)
        if auth.scheme == "digest":
            self.imports.add("from requests.auth import HTTPDigestAuth")
            return f"HTTPDigestAuth({self.word_expr(auth.user)}, {password if auth.prompt else self.word_expr(auth.password or EMPTY)})"
        if auth.scheme == "ntlm":
            self.imports.add("from requests_ntlm import HttpNtlmAuth")
            return f"HttpNtlmAuth({self.word_expr(auth.user)}, {password if auth.prompt else self.word_expr(auth.password or EMPTY)})"
        return f"({user}, {password})"

    def auth_text(self, word: Word) -> str:
        return self.text_value(word)

    def proxies_expr(self) -> str | None:
        proxy = self.ir.proxy
        if proxy is None:
            return None
        if proxy.disabled:
            return '{"http": None, "https": None}'
        if proxy.url is None:
            return None
        url = self.word_expr(proxy.url)
        return f'{{"http": {url}, "https": {url}}}'

    def method_parts(self) -> tuple[str, str | None]:
        method = self.ir.method
        prefix = "session" if self.ir.needs_session else "requests"
        if method.is_literal:
            name = _METHOD_FUNCS.get(method.text)
            if name is not None:
                return f"{prefix}.{name}", None
            return f"{prefix}.request", pystr(method.text)
        return f"{prefix}.request", self.word_expr(method)

    def follow_kwarg(self, func: str) -> str | None:
        follow = self.ir.follow_redirects
        default = not func.endswith(".head")
        if func.endswith(".request") and self.ir.method.is_literal and self.ir.method.text == "HEAD":
            default = True
        if func.endswith(".request"):
            default = True
        if follow == default:
            return None
        return f"allow_redirects={'True' if follow else 'False'}"

    def body_setup(self, kwargs: list[tuple[str, str]], defs: list[str]) -> None:
        ir = self.ir
        body = ir.body
        if body is None:
            return
        if isinstance(body, JsonBody):
            defs.append(f"json_data = {py_literal(body.value)}")
            kwargs.append(("json", "json_data"))
        elif isinstance(body, FormBody):
            keys = [k for k, _ in body.pairs]
            if len(keys) == len(set(keys)):
                dict_text = py_literal({k: v for k, v in body.pairs})
                defs.append(f"data = {dict_text}")
            else:
                items = "".join(f"    ({pystr(k)}, {pystr(v)}),\n" for k, v in body.pairs)
                defs.append("data = [\n" + items + "]")
            kwargs.append(("data", "data"))
        elif isinstance(body, UploadBody):
            if body.path is None:
                self.imports.add("import sys")
                kwargs.append(("data", "sys.stdin.buffer"))
            else:
                self.stream_files.append(("upload", self.word_expr(body.path)))
                kwargs.append(("data", "upload"))
        elif isinstance(body, MultipartBody):
            self.multipart_setup(body, kwargs, defs)
        elif isinstance(body, DataBody):
            self.data_setup(body, kwargs, defs)

    def data_setup(self, body: DataBody, kwargs: list[tuple[str, str]], defs: list[str]) -> None:
        chunks = body.chunks
        if len(chunks) == 1 and isinstance(chunks[0], FileChunk):
            only = chunks[0]
            if not only.strip_newlines and not only.encoded and not only.prefix:
                if only.path is None:
                    self.imports.add("import sys")
                    kwargs.append(("data", "sys.stdin.buffer"))
                else:
                    self.stream_files.append(("body_file", self.word_expr(only.path)))
                    kwargs.append(("data", "body_file"))
                return
        literal = body.literal
        if literal is not None:
            text = literal.text
            as_bytes = has_surrogates(text)
            non_ascii = any(ord(c) > 0x7F for c in text)
            defs.extend(self.assign_literal("data", text, as_bytes, encode=non_ascii and not as_bytes))
            kwargs.append(("data", "data"))
            return
        has_file = any(isinstance(c, FileChunk) for c in chunks)
        if has_file:
            pieces = [self.chunk_bytes(c) for c in chunks]
            kind_bytes = True
        else:
            pieces = [self.chunk_str(c) for c in chunks]
            kind_bytes = False
        expr = " + ".join(pieces)
        if not kind_bytes:
            expr = f'({expr}).encode("utf-8")'
        if len(expr) > 100 and len(pieces) > 1:
            defs.append("data = (")
            joined = pieces
            if kind_bytes:
                defs.extend(f"    {p}" + (" +" if i < len(joined) - 1 else "") for i, p in enumerate(joined))
                defs.append(")")
            else:
                defs.extend(f"    {p}" + (" +" if i < len(joined) - 1 else "") for i, p in enumerate(joined))
                defs.append(').encode("utf-8")')
        else:
            defs.append(f"data = {expr}")
        kwargs.append(("data", "data"))

    def multipart_setup(self, body: MultipartBody, kwargs: list[tuple[str, str]], defs: list[str]) -> None:
        lines = ["files = ["]
        for f in body.fields:
            name = self.word_expr(f.name)
            if f.kind == "text":
                assert f.value is not None
                value = self.text_value(f.value)
                if f.content_type is None and not f.headers:
                    lines.append(f"    ({name}, (None, {value})),")
                    continue
                parts = ["None", value]
            elif f.kind == "text-file":
                var = self.read_file_var(f.path)
                parts = ["None", var]
            else:
                if f.path is None:
                    self.imports.add("import sys")
                    handle = "sys.stdin.buffer"
                else:
                    handle = f"file_{len([1 for v, _ in self.stream_files if v.startswith('file_')]) + 1}"
                    self.stream_files.append((handle, self.word_expr(f.path)))
                if f.filename is not None:
                    filename = self.text_value(f.filename)
                elif f.derive_filename and f.path is not None:
                    self.imports.add("import os")
                    filename = f"os.path.basename({self.word_expr(f.path)})"
                else:
                    filename = "None"
                parts = [filename, handle]
            if f.content_type is not None:
                parts.append(self.word_expr(f.content_type))
            elif f.headers:
                parts.append("None")
            if f.headers:
                hdr = ", ".join(f"{self.word_expr(k)}: {self.word_expr(v)}" for k, v in f.headers)
                parts.append("{" + hdr + "}")
            lines.append(f"    ({name}, ({', '.join(parts)})),")
        lines.append("]")
        self.files_def = lines
        kwargs.append(("files", "files"))

    files_def: list[str] | None = None

    def build(self) -> Unit:
        ir = self.ir
        self.imports.add("import requests")
        top: list[str] = []
        session = ir.needs_session
        if session:
            top.append("session = requests.Session()")
            cookies = ir.cookies
            if cookies.files or cookies.jar_out is not None:
                self.imports.add("from http.cookiejar import MozillaCookieJar")
                if cookies.jar_out is not None:
                    top.append(f"session.cookies = MozillaCookieJar({self.word_expr(cookies.jar_out)})")
                else:
                    top.append("session.cookies = MozillaCookieJar()")
                for f in cookies.files:
                    top.append(f"session.cookies.load({self.word_expr(f)}, ignore_discard=True, ignore_expires=True)")
                if cookies.junk_session and cookies.files:
                    top.append("session.cookies.clear_session_cookies()")
            if ir.max_redirs is not None and ir.follow_redirects:
                if ir.max_redirs.value is not None and ir.max_redirs.value < 0:
                    top.append("session.max_redirects = 1000000")
                else:
                    top.append(f"session.max_redirects = {self.number_expr(ir.max_redirs)}")

        defs: list[str] = []
        kwargs: list[tuple[str, str]] = []

        header_items = self.build_header_items()
        if header_items:
            defs.append("headers = {")
            defs.extend(f"    {k}: {v}," for k, v in header_items)
            defs.append("}")
            kwargs.append(("headers", "headers"))

        cookie_items = self.cookie_items()
        if cookie_items:
            defs.append("cookies = {")
            defs.extend(f"    {k}: {v}," for k, v in cookie_items)
            defs.append("}")
            kwargs.append(("cookies", "cookies"))

        auth = self.auth_expr()
        if auth:
            kwargs.append(("auth", auth))

        self.body_setup(kwargs, defs)

        url_lines, url_arg = self.url_setup()
        func, method_arg = self.method_parts()
        follow = self.follow_kwarg(func)
        send_kwargs: list[tuple[str, str]] = []
        if ir.prepared_url_required:
            send_kwargs.append(("allow_redirects", "True" if ir.follow_redirects else "False"))
        elif follow:
            send_kwargs.append(tuple(follow.split("=", 1)))
        timeout = self.timeout_expr()
        if timeout:
            send_kwargs.append(("timeout", timeout))
        verify = self.verify_expr()
        if verify:
            send_kwargs.append(("verify", verify))
        cert = self.cert_expr()
        if cert:
            send_kwargs.append(("cert", cert))
        proxies = self.proxies_expr()
        if proxies:
            send_kwargs.append(("proxies", proxies))

        request_lines: list[str] = []
        if ir.prepared_url_required:
            request_lines = self.prepared_request(method_arg, func, kwargs, send_kwargs, url_arg)
        else:
            args = [url_arg] if method_arg is None else [method_arg, url_arg]
            args += [f"{k}={v}" for k, v in kwargs]
            args += [f"{k}={v}" for k, v in send_kwargs]
            request_lines = self.format_call(func, args)

        body: list[str] = []
        body.extend(top)
        if top and (defs or self.pre or url_lines):
            body.append("")
        body.extend(self.pre)
        if self.pre and defs:
            body.append("")
        body.extend(url_lines)
        body.extend(defs)
        if body and body[-1] != "":
            body.append("")
        wrapped = list(request_lines)
        if self.files_def is not None:
            wrapped = self.files_def + wrapped
        if self.stream_files:
            if len(self.stream_files) == 1:
                var, path = self.stream_files[0]
                header = [f'with open({path}, "rb") as {var}:']
            else:
                header = ["with ("]
                header.extend(f'    open({path}, "rb") as {var},' for var, path in self.stream_files)
                header.append("):")
            body.extend(header)
            body.extend("    " + line for line in wrapped)
        else:
            body.extend(wrapped)

        post = self.post_actions()
        if post:
            body.append("")
            body.extend(post)

        return Unit(body, self.imports, self.uses_unresolved)

    def prepared_request(self, method_arg: str | None, func: str, kwargs: list[tuple[str, str]], send_kwargs: list[tuple[str, str]], url_arg: str) -> list[str]:
        ir = self.ir
        method_expr = method_arg
        if method_expr is None:
            method_expr = pystr(ir.method.text.upper())
        req_kwargs = [f"{k}={v}" for k, v in kwargs]
        lines = self.format_assign("request", "requests.Request", [method_expr, url_arg] + req_kwargs)
        lines.append("prepared = session.prepare_request(request)")
        lines.append(f"prepared.url = {url_arg}")
        verify = dict(send_kwargs).get("verify", "True")
        cert = dict(send_kwargs).get("cert", "None")
        proxies = dict(send_kwargs).get("proxies", "{}")
        lines.append(f"settings = session.merge_environment_settings(prepared.url, {proxies}, None, {verify}, {cert})")
        extra = [f"{k}={v}" for k, v in send_kwargs if k in ("allow_redirects", "timeout")]
        lines.extend(self.format_assign("response", "session.send", ["prepared"] + extra + ["**settings"]))
        return lines

    def resp(self) -> RespExprs:
        return RespExprs(
            status="response.status_code",
            reason="response.reason",
            header_items="response.headers.items()",
            body="response.content",
            text="response.text",
            url="response.url",
            redirects="len(response.history)",
            version='"HTTP/1.1"',
            method="response.request.method",
            header_get=lambda name: f'response.headers.get({name}, "")',
            raise_lines=["response.raise_for_status()"],
            elapsed="response.elapsed.total_seconds()",
        )

    def cookie_save_line(self) -> str:
        return "session.cookies.save(ignore_discard=True, ignore_expires=True)"

    def post_actions(self) -> list[str]:
        return self.output_actions(self.resp())

    def check(self) -> list[Diagnostic]:
        ir = self.ir
        out = self.common_limits()
        if ir.http_version in ("2", "2-prior"):
            out.append(Diagnostic("backend-limit", "[requests] requests only speaks HTTP/1.1; use --backend httpx for HTTP/2", "warning"))
        return out


class HttpxBackend(Backend):
    name = "httpx"
    description = "httpx (sync; optional HTTP/2 via h2)"
    packages = ("httpx",)
    supports_duplicate_headers = False
    default_headers_note = "httpx adds its own default headers (User-Agent, Accept, Accept-Encoding, Connection) where curl would send User-Agent and Accept: */*"
    limitations = (
        "written for httpx 0.27+; a single proxy= is generated (no separate http/https proxies, no per-host NO_PROXY exclusions)",
        "--path-as-is is not reproduced: httpx.URL normalizes dot segments like curl's default behaviour",
        "%{time_total} is measured with time.monotonic() around the call, not httpx's internal timers",
        "NTLM, --negotiate and --anyauth preemptive probing are not available",
    )

    def auth_expr(self) -> str | None:
        auth = self.ir.auth
        if auth is None:
            return None
        pair = self.auth_password()
        assert pair is not None
        user, password = pair
        if auth.scheme == "digest":
            return f"httpx.DigestAuth({self.word_expr(auth.user)}, {password if auth.prompt else self.word_expr(auth.password or EMPTY)})"
        if auth.scheme == "ntlm":
            raise UnsupportedFeatureError("NTLM auth has no httpx equivalent in this converter")
        return f"({user}, {password})"

    def proxy_expr(self) -> str | None:
        proxy = self.ir.proxy
        if proxy is None:
            return None
        if proxy.disabled:
            return None
        if proxy.url is None:
            return None
        return self.word_expr(proxy.url)

    def method_parts(self) -> tuple[str, str | None]:
        method = self.ir.method
        if method.is_literal:
            name = _METHOD_FUNCS.get(method.text)
            if name is not None:
                return f"client.{name}", None
        return "client.request", self.word_expr(method)

    def follow_kwarg(self) -> str | None:
        follow = self.ir.follow_redirects
        if not follow:
            return "follow_redirects=False"
        return None

    def body_setup(self, kwargs: list[tuple[str, str]], defs: list[str]) -> None:
        ir = self.ir
        body = ir.body
        if body is None:
            return
        if isinstance(body, JsonBody):
            defs.append(f"json_data = {py_literal(body.value)}")
            kwargs.append(("json", "json_data"))
        elif isinstance(body, FormBody):
            arg = self.raw_body(defs, [], True)
            assert arg is not None
            kwargs.append(("data", arg))
        elif isinstance(body, MultipartBody):
            fields = self.multipart_fields(self.stream_files, False)
            lines = ["files = ["]
            for f in fields:
                name = f["name"]
                if f["kind"] == "text" and f["ctype"] is None and not f["headers"]:
                    lines.append(f"    ({name}, (None, {f['value']})),")
                    continue
                parts = [f["filename"] or "None", f["value"]]
                if f["ctype"] is not None:
                    parts.append(f["ctype"])
                elif f["headers"]:
                    parts.append("None")
                if f["headers"]:
                    hdr = ", ".join(f"{k}: {v}" for k, v in f["headers"])
                    parts.append("{" + hdr + "}")
                lines.append(f"    ({name}, ({', '.join(parts)})),")
            lines.append("]")
            self.files_def = lines
            kwargs.append(("files", "files"))
        elif isinstance(body, UploadBody):
            arg = self.raw_body(defs, self.stream_files, False)
            kwargs.append(("content", arg))
        elif isinstance(body, DataBody):
            arg = self.raw_body(defs, self.stream_files, False)
            kwargs.append(("content", arg))

    files_def: list[str] | None = None

    def resp(self) -> RespExprs:
        return RespExprs(
            status="response.status_code",
            reason="response.reason_phrase",
            header_items="response.headers.items()",
            body="response.content",
            text="response.text",
            url="str(response.url)",
            redirects="len(response.history)",
            version="response.http_version",
            method="response.request.method",
            header_get=lambda name: f'response.headers.get({name}, "")',
            raise_lines=["response.raise_for_status()"],
            elapsed=None,
        )

    def post_actions(self) -> list[str]:
        if self.needs_body() or (self.ir.output.write_out and any(p.kind == "var" and p.value == "time_total" for p in self.ir.output.write_out)):
            self.imports.add("import time")
        return self.output_actions(self.resp())

    def build(self) -> Unit:
        ir = self.ir
        self.imports.add("import httpx")
        top: list[str] = []
        needs_client = ir.cookies.files or ir.cookies.jar_out is not None or (ir.max_redirs is not None and ir.follow_redirects) or ir.auth is not None or self.proxy_expr() or not ir.verify or ir.ca_path is not None or ir.cert is not None
        if needs_client:
            client_kwargs: list[str] = []
            auth = self.auth_expr()
            if auth:
                client_kwargs.append(f"auth={auth}")
            verify = self.verify_expr()
            if verify:
                client_kwargs.append(f"verify={verify}")
            cert = self.cert_expr()
            if cert:
                client_kwargs.append(f"cert={cert}")
            proxy = self.proxy_expr()
            if proxy:
                client_kwargs.append(f"proxy={proxy}")
            if ir.max_redirs is not None and ir.follow_redirects:
                client_kwargs.append(f"max_redirects={self.redirect_count_expr()}")
            top.append(f"client = httpx.Client({', '.join(client_kwargs)})")
            if ir.cookies.files or ir.cookies.jar_out is not None:
                self.imports.add("from http.cookiejar import MozillaCookieJar")
                jar_arg = self.word_expr(ir.cookies.jar_out) if ir.cookies.jar_out is not None else ""
                top.append(f"jar = MozillaCookieJar({jar_arg})" if jar_arg else "jar = MozillaCookieJar()")
                for f in ir.cookies.files:
                    top.append(f"jar.load({self.word_expr(f)}, ignore_discard=True, ignore_expires=True)")
                top.append("client.cookies = jar")

        defs: list[str] = []
        kwargs: list[tuple[str, str]] = []
        headers, _ = self.header_plan(drop_json=True, drop_form=True)
        if headers:
            defs.append("headers = {")
            defs.extend(f"    {k}: {v}," for k, v in headers)
            defs.append("}")
            kwargs.append(("headers", "headers"))
        cookies = [(self.word_expr(k), self.text_value(v)) for k, v in (ir.cookies.pairs or [])]
        if cookies:
            defs.append("cookies = {")
            defs.extend(f"    {k}: {v}," for k, v in cookies)
            defs.append("}")
            kwargs.append(("cookies", "cookies"))
        if not needs_client and ir.auth is not None:
            auth = self.auth_expr()
            if auth:
                kwargs.append(("auth", auth))
        self.body_setup(kwargs, defs)

        url_lines, url_arg = self.url_setup()
        func, method_arg = self.method_parts()
        if not needs_client:
            func = func.replace("client.", "httpx.")
        follow = self.follow_kwarg()
        send_kwargs = []
        if follow:
            send_kwargs.append(tuple(follow.split("=", 1)))
        timeout = self.timeout_expr()
        if timeout:
            send_kwargs.append(("timeout", timeout))
        if not needs_client:
            verify = self.verify_expr()
            if verify:
                send_kwargs.append(("verify", verify))
            cert = self.cert_expr()
            if cert:
                send_kwargs.append(("cert", cert))
            proxy = self.proxy_expr()
            if proxy:
                send_kwargs.append(("proxy", proxy))

        args = [url_arg] if method_arg is None else [method_arg, url_arg]
        args += [f"{k}={v}" for k, v in kwargs]
        args += [f"{k}={v}" for k, v in send_kwargs]
        call_lines = self.format_call(func, args)

        body: list[str] = []
        body.extend(top)
        if top and (defs or self.pre or url_lines):
            body.append("")
        body.extend(self.pre)
        if self.pre and defs:
            body.append("")
        body.extend(url_lines)
        body.extend(defs)
        if body and body[-1] != "":
            body.append("")
        wrapped = (self.files_def or []) + call_lines
        if self.stream_files:
            body.extend(self.stream_header(self.stream_files))
            body.extend("    " + l for l in wrapped)
        else:
            body.extend(wrapped)
        post = self.post_actions()
        if post:
            body.append("")
            body.extend(post)
        if needs_client:
            body.append("")
            body.append("client.close()")
        return Unit(body, self.imports, self.uses_unresolved)

    def redirect_count_expr(self) -> str:
        num = self.ir.max_redirs
        assert num is not None
        if num.value is not None and num.value < 0:
            return "1000000"
        return self.number_expr(num)

    def check(self) -> list[Diagnostic]:
        ir = self.ir
        out = self.common_limits()
        if ir.auth is not None and ir.auth.scheme == "ntlm":
            out.append(self.limit("NTLM auth is not supported; the generated code will fail at the auth= call"))
        if ir.prepared_url_required:
            out.append(self.limit("--path-as-is is not reproduced; dot segments in the path are normalized by httpx.URL"))
        if ir.proxy is not None and ir.proxy.no_proxy:
            out.append(self.limit("--noproxy host lists are not applied"))
        if ir.cookies.jar_out is not None:
            out.append(self.limit("-c/--cookie-jar is not saved: httpx.Client.cookies copies entries into its own internal jar, not the MozillaCookieJar object, so nothing is written back to the file", "warning"))
        return out


class UrllibBackend(Backend):
    name = "urllib"
    description = "urllib (standard library only, no third-party packages)"
    packages = ()
    supports_duplicate_headers = False
    default_headers_note = "urllib sends minimal default headers (no User-Agent unless Python's default 'Python-urllib/x.y' counts); curl's own defaults are not reproduced"
    limitations = (
        "no automatic response decompression (gzip/br/zstd) even though a request may ask for it",
        "no built-in NTLM, digest-with-SOCKS, or multipart streaming; multipart bodies are built fully in memory",
        "--path-as-is is not reproduced: urllib normalizes dot segments in the request path",
        "response text is decoded as UTF-8 with errors replaced, not sniffed from headers like requests does",
        "redirect history and HTTP version of the response are not exposed by http.client, so %{num_redirects} and %{http_version} are approximated",
    )

    def auth_expr(self) -> str | None:
        return None

    def method_parts(self) -> tuple[str, str | None]:
        return "urlopen", None

    def multipart_encoder_helper(self) -> list[str]:
        return [
            "def encode_multipart(fields):",
            '    boundary = "curl2py" + secrets.token_hex(16)',
            "    parts = []",
            "    for name, value, filename, content_type, extra_headers in fields:",
            '        lines = [b"--" + boundary.encode()]',
            '        disposition = f\'form-data; name="{name}"\'',
            "        if filename is not None:",
            '            disposition += f\'; filename="{filename}"\'',
            '        lines.append(("Content-Disposition: " + disposition).encode())',
            "        if content_type is not None:",
            '            lines.append(("Content-Type: " + content_type).encode())',
            "        for header_name, header_value in extra_headers.items():",
            '            lines.append((header_name + ": " + header_value).encode())',
            '        lines.append(b"")',
            "        lines.append(value.read() if hasattr(value, 'read') else (value if isinstance(value, bytes) else value.encode()))",
            '        parts.append(b"\\r\\n".join(lines))',
            '    body = b"\\r\\n".join(parts) + b"\\r\\n--" + boundary.encode() + b"--\\r\\n"',
            '    return "multipart/form-data; boundary=" + boundary, body',
        ]

    def multipart_setup(self, defs: list[str], read_streams: bool) -> str:
        self.imports.add("import secrets")
        fields = self.multipart_fields([], True)
        defs.append("fields = [")
        for f in fields:
            headers = "{" + ", ".join(f"{k}: {v}" for k, v in f["headers"]) + "}"
            defs.append(f"    ({f['name']}, {f['value']}, {f['filename'] or 'None'}, {f['ctype'] or 'None'}, {headers}),")
        defs.append("]")
        defs.append("content_type, data = encode_multipart(fields)")
        return "content_type, data"

    def resp(self) -> RespExprs:
        return RespExprs(
            status="response.status",
            reason="response.reason",
            header_items="response.headers.items()",
            body="body",
            text="body.decode(errors='replace')",
            url="response.geturl()",
            redirects=None,
            version='("HTTP/1.1" if response.version == 11 else "HTTP/1.0")',
            method="req.get_method()",
            header_get=lambda name: f"response.headers.get({name}, \"\")",
            raise_lines=["if response.status >= 400:", "    raise urllib.error.HTTPError(response.geturl(), response.status, response.reason, response.headers, None)"],
            elapsed=None,
        )

    def post_actions(self) -> list[str]:
        self.imports.add("import urllib.error")
        lines: list[str] = []
        if self.needs_body():
            lines.append("body = response.read()")
        elif self.ir.output.write_out and any(p.kind == "var" and p.value == "size_download" for p in self.ir.output.write_out):
            lines.append("body = response.read()")
        if self.ir.output.write_out and any(p.kind == "var" and p.value == "time_total" for p in self.ir.output.write_out):
            self.imports.add("import time")
        lines.extend(self.output_actions(self.resp()))
        return lines

    def no_redirect_helper(self) -> list[str]:
        return [
            "class NoRedirect(urllib.request.HTTPRedirectHandler):",
            "    def redirect_request(self, *args):",
            "        return None",
        ]

    def build(self) -> Unit:
        ir = self.ir
        self.imports.add("import urllib.request")
        helpers: dict[str, list[str]] = {}
        top: list[str] = []
        opener_parts: list[str] = []
        if not ir.follow_redirects:
            helpers["no_redirect"] = self.no_redirect_helper()
            opener_parts.append("NoRedirect()")
        if ir.cookies.files or ir.cookies.jar_out is not None:
            self.imports.add("from http.cookiejar import MozillaCookieJar")
            self.imports.add("import urllib.request")
            jar_arg = self.word_expr(ir.cookies.jar_out) if ir.cookies.jar_out is not None else ""
            top.append(f"jar = MozillaCookieJar({jar_arg})" if jar_arg else "jar = MozillaCookieJar()")
            for f in ir.cookies.files:
                top.append(f"jar.load({self.word_expr(f)}, ignore_discard=True, ignore_expires=True)")
            opener_parts.append("urllib.request.HTTPCookieProcessor(jar)")
        tls_lines, context = self.tls_lines()
        top.extend(tls_lines)
        if context:
            opener_parts.append(f"urllib.request.HTTPSHandler(context={context})")
        proxy = self.ir.proxy
        if proxy is not None:
            if proxy.disabled:
                opener_parts.append("urllib.request.ProxyHandler({})")
            elif proxy.url is not None:
                purl = self.word_expr(proxy.url)
                opener_parts.append(f'urllib.request.ProxyHandler({{"http": {purl}, "https": {purl}}})')
        if opener_parts:
            top.append(f"opener = urllib.request.build_opener({', '.join(opener_parts)})")

        defs: list[str] = []
        headers, _ = self.header_plan(drop_json=True, drop_form=True)
        if ir.auth is not None:
            auth = ir.auth
            if auth.scheme == "digest":
                self.imports.add("import urllib.request")
                pwd_mgr = ["password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()", f"password_mgr.add_password(None, {self.word_expr(ir.url)}, {self.word_expr(auth.user)}, {self.auth_password()[1] if self.auth_password() else pystr('')})"]
                top[:0] = pwd_mgr
                opener_parts.append("urllib.request.HTTPDigestAuthHandler(password_mgr)")
                top[-1] = f"opener = urllib.request.build_opener({', '.join(opener_parts)})"
            elif auth.scheme == "ntlm":
                raise UnsupportedFeatureError("NTLM auth has no urllib equivalent in this converter")
            else:
                self.imports.add("import base64")
                pair = self.auth_password()
                assert pair is not None
                user_part = auth.user.text if auth.user.is_literal else None
                token = f"base64.b64encode(({self.word_expr(auth.user)} + \":\" + {pair[1]}).encode()).decode()" if not auth.prompt else f"base64.b64encode(({self.word_expr(auth.user)} + \":\" + getpass.getpass()).encode()).decode()"
                if auth.prompt:
                    self.imports.add("import getpass")
                headers.append((pystr("Authorization"), f'"Basic " + {token}'))

        body_arg = "None"
        content_type_override: str | None = None
        if isinstance(ir.body, JsonBody):
            self.imports.add("import json")
            defs.append(f"json_data = {py_literal(ir.body.value)}")
            defs.append("data = json.dumps(json_data).encode()")
            body_arg = "data"
        elif isinstance(ir.body, FormBody):
            self.imports.add("import urllib.parse")
            defs.append(f"data = urllib.parse.urlencode({py_literal(ir.body.pairs)}).encode()")
            body_arg = "data"
        elif isinstance(ir.body, MultipartBody):
            helpers["multipart"] = self.multipart_encoder_helper()
            self.multipart_setup(defs, True)
            content_type_override = "content_type"
            body_arg = "data"
        elif isinstance(ir.body, (DataBody, UploadBody)):
            arg = self.raw_body(defs, [], True)
            body_arg = arg or "None"

        if headers:
            defs.append("headers = {")
            defs.extend(f"    {k}: {v}," for k, v in headers)
            defs.append("}")
        else:
            defs.append("headers = {}")
        if content_type_override:
            defs.append(f"headers[{pystr('Content-Type')}] = {content_type_override}")

        url_lines, url_arg = self.url_setup()
        method = ir.method
        method_arg = pystr(method.text.upper()) if method.is_literal else f"({self.word_expr(method)}).upper()"

        body_block: list[str] = []
        body_block.extend(top)
        if top:
            body_block.append("")
        body_block.extend(self.pre)
        if self.pre:
            body_block.append("")
        body_block.extend(url_lines)
        body_block.extend(defs)
        body_block.append("")
        body_block.append(f"req = urllib.request.Request({url_arg}, data={body_arg}, headers=headers, method={method_arg})")
        timeout = self.timeout_expr()
        opener_call = "opener.open" if opener_parts else "urllib.request.urlopen"
        open_args = "req" + (f", timeout={timeout}" if timeout else "")
        body_block.append(f"response = {opener_call}({open_args})")
        body_block.append("")
        body_block.extend(self.post_actions())
        unit = Unit(body_block, self.imports, self.uses_unresolved)
        unit.helpers = helpers
        return unit

    def check(self) -> list[Diagnostic]:
        ir = self.ir
        out = self.common_limits()
        if ir.compressed:
            out.append(self.limit("--compressed has no effect: urlopen does not send Accept-Encoding or decompress responses"))
        if ir.auth is not None and ir.auth.scheme == "ntlm":
            out.append(self.limit("NTLM auth is not supported; the generated code will fail"))
        if ir.prepared_url_required:
            out.append(self.limit("--path-as-is is not reproduced; urllib normalizes dot segments in the path"))
        if ir.max_redirs is not None and ir.follow_redirects:
            out.append(self.limit("--max-redirs is not enforced; redirects are followed without a limit", "warning"))
        if ir.proxy is not None and ir.proxy.no_proxy:
            out.append(self.limit("--noproxy host lists are not applied"))
        if ir.cookies.jar_out is not None:
            out.append(self.limit("-c/--cookie-jar: the jar is saved only if you add jar.save(...) yourself after reading the response; this is not generated automatically"))
        return out


class AiohttpBackend(Backend):
    name = "aiohttp"
    description = "aiohttp (async; generated code is wrapped in asyncio.run)"
    packages = ("aiohttp",)
    is_async = True
    supports_duplicate_headers = True
    default_headers_note = "aiohttp adds its own default headers (User-Agent, Accept-Encoding) where curl would send User-Agent and Accept: */*"
    limitations = (
        "digest, NTLM, --negotiate and --anyauth are not supported; only basic auth is generated",
        "--path-as-is is not reproduced: aiohttp normalizes dot segments in the request path",
        "%{time_total} is measured with time.monotonic() around the call, not aiohttp's internal timers",
        "a cookie jar loaded with -b/-c uses http.cookiejar.MozillaCookieJar through aiohttp's CookieJar wrapper; exact Netscape-file round-tripping is not guaranteed",
    )

    def auth_expr(self) -> str | None:
        auth = self.ir.auth
        if auth is None:
            return None
        if auth.scheme != "basic":
            raise UnsupportedFeatureError(f"--{auth.scheme} auth has no aiohttp equivalent in this converter")
        pair = self.auth_password()
        assert pair is not None
        user, password = pair
        return f"aiohttp.BasicAuth({user}, {password})"

    def method_parts(self) -> tuple[str, str | None]:
        method = self.ir.method
        if method.is_literal:
            return "session.request", pystr(method.text.upper())
        return "session.request", f"({self.word_expr(method)}).upper()"

    def body_setup(self, kwargs: list[tuple[str, str]], defs: list[str]) -> None:
        ir = self.ir
        body = ir.body
        if body is None:
            return
        if isinstance(body, JsonBody):
            defs.append(f"json_data = {py_literal(body.value)}")
            kwargs.append(("json", "json_data"))
        elif isinstance(body, FormBody):
            arg = self.raw_body(defs, [], True)
            kwargs.append(("data", arg))
        elif isinstance(body, MultipartBody):
            fields = self.multipart_fields(self.stream_files, True)
            lines = ["form = aiohttp.FormData()"]
            for f in fields:
                if f["kind"] == "text":
                    lines.append(f"form.add_field({f['name']}, {f['value']})")
                else:
                    extra = ""
                    if f["filename"] is not None:
                        extra += f", filename={f['filename']}"
                    if f["ctype"] is not None:
                        extra += f", content_type={f['ctype']}"
                    lines.append(f"form.add_field({f['name']}, {f['value']}{extra})")
            self.form_def = lines
            kwargs.append(("data", "form"))
        elif isinstance(body, (DataBody, UploadBody)):
            arg = self.raw_body(defs, [], True)
            kwargs.append(("data", arg or "None"))

    form_def: list[str] | None = None

    def resp(self) -> RespExprs:
        return RespExprs(
            status="response.status",
            reason="response.reason",
            header_items="response.headers.items()",
            body="body",
            text="body.decode(errors='replace')",
            url="str(response.url)",
            redirects="len(response.history)",
            version='f"HTTP/{response.version.major}.{response.version.minor}"',
            method="response.method",
            header_get=lambda name: f"response.headers.get({name}, \"\")",
            raise_lines=["response.raise_for_status()"],
            elapsed=None,
        )

    def post_actions(self) -> list[str]:
        lines: list[str] = []
        if self.needs_body() or (self.ir.output.write_out and any(p.kind == "var" and p.value == "size_download" for p in self.ir.output.write_out)):
            lines.append("body = await response.read()")
        if self.ir.output.write_out and any(p.kind == "var" and p.value == "time_total" for p in self.ir.output.write_out):
            self.imports.add("import time")
        lines.extend(self.output_actions(self.resp()))
        return lines

    def build(self) -> Unit:
        ir = self.ir
        self.imports.add("import aiohttp")
        session_lines: list[str] = []
        session_kwargs: list[str] = []
        auth = self.auth_expr()
        if auth:
            session_kwargs.append(f"auth={auth}")
        if ir.cookies.files or ir.cookies.jar_out is not None:
            self.imports.add("from http.cookiejar import MozillaCookieJar")
            jar_arg = self.word_expr(ir.cookies.jar_out) if ir.cookies.jar_out is not None else ""
            session_lines.append(f"jar = MozillaCookieJar({jar_arg})" if jar_arg else "jar = MozillaCookieJar()")
            for f in ir.cookies.files:
                session_lines.append(f"jar.load({self.word_expr(f)}, ignore_discard=True, ignore_expires=True)")
            session_kwargs.append("cookie_jar=aiohttp.CookieJar()")
        connector_kwargs: list[str] = []
        if not ir.verify:
            connector_kwargs.append("ssl=False")
        elif ir.ca_path is not None or ir.cert is not None:
            tls_lines, context = self.tls_lines()
            session_lines.extend(tls_lines)
            connector_kwargs.append(f"ssl={context}")
        if connector_kwargs:
            session_kwargs.append(f"connector=aiohttp.TCPConnector({', '.join(connector_kwargs)})")

        defs: list[str] = []
        kwargs: list[tuple[str, str]] = []
        has_dupes = bool(duplicate_header_names(ir))
        headers, _ = self.header_plan(drop_json=True, drop_form=True, merge=not has_dupes)
        if headers:
            if has_dupes:
                defs.append("headers = [")
                defs.extend(f"    ({k}, {v})," for k, v in headers)
                defs.append("]")
            else:
                defs.append("headers = {")
                defs.extend(f"    {k}: {v}," for k, v in headers)
                defs.append("}")
            kwargs.append(("headers", "headers"))
        cookies = [(self.word_expr(k), self.text_value(v)) for k, v in (ir.cookies.pairs or [])]
        if cookies:
            defs.append("cookies = {")
            defs.extend(f"    {k}: {v}," for k, v in cookies)
            defs.append("}")
            kwargs.append(("cookies", "cookies"))
        self.body_setup(kwargs, defs)
        if self.form_def:
            defs.extend(self.form_def)
            self.form_def = None

        url_lines, url_arg = self.url_setup()
        func, method_arg = self.method_parts()
        send_kwargs: list[tuple[str, str]] = []
        if not ir.follow_redirects:
            send_kwargs.append(("allow_redirects", "False"))
        timeout = self.timeout_expr()
        if timeout:
            send_kwargs.append(("timeout", f"aiohttp.ClientTimeout(total={timeout})"))
        proxy = ir.proxy
        if proxy is not None and proxy.url is not None and not proxy.disabled:
            send_kwargs.append(("proxy", self.word_expr(proxy.url)))

        args = [method_arg, url_arg]
        args += [f"{k}={v}" for k, v in kwargs]
        args += [f"{k}={v}" for k, v in send_kwargs]
        request_lines = self.format_async_with(func, args)

        request_contents: list[str] = []
        post = self.post_actions()
        if not post:
            post = ["await response.read()"]
        if request_contents:
            request_contents.append("")
        request_contents.extend(post)
        request_block = request_lines + indent_block(request_contents)
        if self.stream_files:
            request_block = self.stream_header(self.stream_files) + indent_block(request_block)

        session_body: list[str] = []
        session_body.extend(self.pre)
        if self.pre and (url_lines or defs):
            session_body.append("")
        session_body.extend(url_lines)
        session_body.extend(defs)
        if session_body and session_body[-1] != "":
            session_body.append("")
        session_body.extend(request_block)

        body: list[str] = []
        body.extend(session_lines)
        body.append(f"async with aiohttp.ClientSession({', '.join(session_kwargs)}) as session:")
        body.extend(indent_block(session_body))
        return Unit(body, self.imports, self.uses_unresolved)

    def format_async_with(self, func: str, args: list[str]) -> list[str]:
        one = f"async with {func}({', '.join(args)}) as response:"
        if len(one) <= 88:
            return [one]
        lines = [f"async with {func}("]
        lines.extend(f"    {a}," for a in args)
        lines.append(") as response:")
        return lines

    def check(self) -> list[Diagnostic]:
        ir = self.ir
        out = self.common_limits()
        if ir.auth is not None and ir.auth.scheme != "basic":
            out.append(self.limit(f"--{ir.auth.scheme} auth is not supported; the generated code will fail at the auth= call"))
        if ir.prepared_url_required:
            out.append(self.limit("--path-as-is is not reproduced; aiohttp normalizes dot segments in the path"))
        if ir.max_redirs is not None and ir.follow_redirects:
            out.append(self.limit("--max-redirs is not enforced by aiohttp's allow_redirects option", "warning"))
        if ir.proxy is not None and ir.proxy.no_proxy:
            out.append(self.limit("--noproxy host lists are not applied"))
        if ir.cookies.jar_out is not None:
            out.append(self.limit("-c/--cookie-jar is not saved: aiohttp.CookieJar does not expose the Netscape file format used by MozillaCookieJar", "warning"))
        return out


PythonGenerator = RequestsBackend


BACKENDS: dict[str, type[Backend]] = {"requests": RequestsBackend, "httpx": HttpxBackend, "urllib": UrllibBackend, "aiohttp": AiohttpBackend}


def get_backend(name: str) -> type[Backend]:
    try:
        return BACKENDS[name]
    except KeyError:
        raise Curl2PyError(f"unknown backend {name!r}; choose one of: {', '.join(sorted(BACKENDS))}") from None


def generate_python(ir: RequestIR, backend: str = "requests") -> str:
    cls = get_backend(backend)
    return assemble([cls(ir).build()], cls)


def expression_diagnostics(ir: RequestIR) -> list[Diagnostic]:
    seen: set[str] = set()
    out: list[Diagnostic] = []
    for expr in collect_expressions(ir):
        if expr.source in seen:
            continue
        seen.add(expr.source)
        if expr.kind == "tilde":
            out.append(Diagnostic("tilde", "an unquoted ~ is the home directory; the generated code uses os.path.expanduser", "info"))
        elif expr.reads_environment:
            out.append(Diagnostic("shell-variable", f"{expr.source} is not substituted; the generated code reads it from os.environ at runtime (export it first)", "warning"))
        else:
            out.append(Diagnostic("unresolved-expression", f"{expr.source} cannot be evaluated by the converter; the generated code raises NotImplementedError until you replace it", "manual"))
    return out


def convert(text: str, dialect: str = "auto", index: int = 0, backend: str = "requests") -> ConversionResult:
    if index < 0:
        raise ParseError(f"command index must be 0 or greater, got {index}")
    cls = get_backend(backend)
    commands = parse_text(text, dialect)
    if index >= len(commands):
        raise ParseError(f"command index {index} out of range ({len(commands)} curl command(s) found)")
    irs = analyze_command(commands[index])
    for ir in irs:
        if len(commands) > 1:
            ir.diagnostics.append(Diagnostic("multiple-commands", f"{len(commands)} curl commands found; command {index + 1} was converted"))
        ir.diagnostics.extend(cls(ir).check())
        ir.diagnostics.extend(expression_diagnostics(ir))
        ir.diagnostics.append(Diagnostic("default-headers", cls.default_headers_note, "info"))
    code = assemble([cls(ir).build() for ir in irs], cls)
    try:
        compile(code, "<curl2py>", "exec")
    except SyntaxError as exc:
        raise CodegenError(f"internal error: generated code does not compile ({exc})") from exc
    if len(irs) == 1:
        diagnostics = irs[0].diagnostics
    else:
        diagnostics = []
        seen: set[tuple[str, str, str]] = set()
        for ir in irs:
            for d in ir.diagnostics:
                key = (d.code, d.message, d.severity)
                if key not in seen:
                    seen.add(key)
                    diagnostics.append(d)
        diagnostics.append(Diagnostic("request-count", f"{len(irs)} requests were generated from this command", "info"))
    return ConversionResult(irs[0], code, diagnostics, irs)


BANNER = (
    "╔══════════════════════════════════╗\n"
    "║             CURL2PY              ║\n"
    "║       cURL → Python Engine       ║\n"
    "╚══════════════════════════════════╝"
)


class Style:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.enabled else text

    def bold(self, text: str) -> str:
        return self.wrap("1", text)

    def cyan(self, text: str) -> str:
        return self.wrap("36", text)

    def red(self, text: str) -> str:
        return self.wrap("31", text)

    def yellow(self, text: str) -> str:
        return self.wrap("33", text)

    def green(self, text: str) -> str:
        return self.wrap("32", text)

    def dim(self, text: str) -> str:
        return self.wrap("2", text)


def color_enabled(stream: Any, force_off: bool = False) -> bool:
    if force_off or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _shorten(text: str, limit: int = 100) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_body(ir: RequestIR) -> list[str]:
    body = ir.body
    if body is None:
        return ["none"]
    if isinstance(body, JsonBody):
        kind = type(body.value).__name__
        size = f", {len(body.value)} top-level entries" if isinstance(body.value, (dict, list)) else ""
        return [f"JSON ({kind}{size}); sent with json=", f"{len(to_bytes(body.text))} bytes of original text"]
    if isinstance(body, FormBody):
        return [f"URL-encoded form, {len(body.pairs)} field(s); sent with data="] + [f"{k} = {_shorten(v, 60)}" for k, v in body.pairs[:20]]
    if isinstance(body, MultipartBody):
        rows = [f"multipart/form-data, {len(body.fields)} part(s); sent with files="]
        for f in body.fields:
            what = {"text": "text", "file": "file", "text-file": "text from file"}[f.kind]
            ref = f.path.text if f.path is not None else (f.value.text if f.value is not None else "<stdin>")
            rows.append(f"{f.name.text}: {what} {_shorten(ref, 60)}" + (f" [{f.content_type.text}]" if f.content_type is not None else ""))
        return rows
    if isinstance(body, UploadBody):
        return [f"file upload (-T) from {body.path.text if body.path is not None else '<stdin>'}"]
    assert isinstance(body, DataBody)
    literal = body.literal
    kinds = "binary/file-backed" if body.binary else "text"
    if literal is not None:
        return [f"raw {kinds} data, {len(to_bytes(literal.text))} bytes; sent with data=" + (" (curl default form Content-Type added)" if body.default_content_type else "")]
    refs = [c.path.text if isinstance(c, FileChunk) and c.path is not None else "<stdin>" for c in body.chunks if isinstance(c, FileChunk)]
    return [f"composed {kinds} data from {len(body.chunks)} chunk(s)" + (f"; files: {', '.join(refs)}" if refs else "") + "; contains runtime expressions"]


def analysis_report(ir: RequestIR, style: Style | None = None) -> str:
    s = style or Style(False)
    lines: list[str] = []

    def section(title: str) -> None:
        lines.append("")
        lines.append(s.bold(s.cyan(title)))

    method_note = "explicit (-X)" if ir.method_explicit else "inferred"
    lines.append(s.bold("Request"))
    lines.append(f"  Method     {ir.method.text}  ({method_note})")
    lines.append(f"  URL        {ir.url.text}")
    if ir.url_chunks:
        lines.append("  URL note   query data from files/expressions is appended at runtime")
    if ir.url_original.text != ir.url.text:
        lines.append(f"  As typed   {ir.url_original.text}")
    if ir.query:
        lines.append("  Query      " + ", ".join(f"{k}={v}" if v is not None else k for k, v in ir.query))
    for extra in ir.extra_urls:
        lines.append(f"  Extra URL  {extra.text} (not converted)")

    section(f"Headers ({len(ir.merged_headers)})")
    if not ir.merged_headers:
        lines.append("  none")
    for m in ir.merged_headers:
        value = "<removed: sent without this header>" if m.value is None else m.value.text
        origin = ", ".join(sorted(set(m.origins) - {"header"}))
        suffix = f"  ({origin})" if origin else ""
        count = len([h for h in ir.headers if h.name.text.lower() == m.name.text.lower()])
        dup = f"  [{count} occurrences merged]" if count > 1 else ""
        lines.append(f"  {m.name.text}: {_shorten(value)}{suffix}{dup}")

    section("Cookies")
    c = ir.cookies
    if c.pairs:
        for k, v in c.pairs:
            lines.append(f"  {k.text} = {_shorten(v.text, 70)}")
    if c.header is not None:
        lines.append(f"  verbatim Cookie header: {_shorten(c.header.text)}")
    for f in c.files:
        lines.append(f"  read from file {f.text}")
    if c.jar_out is not None:
        lines.append(f"  saved to {c.jar_out.text} (-c)")
    if not (c.pairs or c.header is not None or c.files or c.jar_out is not None):
        lines.append("  none")

    section("Authentication")
    if ir.auth is None and ir.bearer is None:
        lines.append("  none")
    if ir.auth is not None:
        pw = "<prompt>" if ir.auth.prompt else ("***" if ir.auth.password else "<empty>")
        lines.append(f"  {ir.auth.scheme} auth for user {ir.auth.user.text!r}, password {pw} (from {ir.auth.source})")
    if ir.bearer is not None:
        lines.append(f"  bearer token in Authorization header ({len(ir.bearer.text)} characters)")

    section("Body")
    for row in describe_body(ir):
        lines.append(f"  {row}")

    section("Behaviour")
    redirect = "follow" if ir.follow_redirects else "do not follow"
    if ir.follow_redirects and ir.max_redirs is not None:
        redirect += f" (max {ir.max_redirs.word.text})"
    lines.append(f"  Redirects     {redirect}")
    timeouts = []
    if ir.timeout_connect is not None:
        timeouts.append(f"connect {ir.timeout_connect.word.text}s")
    if ir.timeout_total is not None:
        timeouts.append(f"total {ir.timeout_total.word.text}s")
    lines.append(f"  Timeouts      {', '.join(timeouts) if timeouts else 'none'}")
    tls = "verification disabled (-k)" if not ir.verify else (f"CA {ir.ca_path.text}" if ir.ca_path is not None else "default verification")
    if ir.cert is not None:
        tls += f", client cert {ir.cert.text}" + (f" key {ir.key.text}" if ir.key is not None else "")
    lines.append(f"  TLS           {tls}")
    if ir.proxy is None:
        proxy = "none"
    elif ir.proxy.disabled:
        proxy = "disabled"
    else:
        proxy = ir.proxy.url.text if ir.proxy.url is not None else "none"
        if ir.proxy.no_proxy:
            proxy += f" (noproxy: {', '.join(ir.proxy.no_proxy)})"
    lines.append(f"  Proxy         {proxy}")
    lines.append(f"  Compression   {'--compressed' if ir.compressed else 'not requested'}")
    lines.append(f"  HTTP version  {ir.http_version or 'default'}")
    outputs = []
    for t in ir.output.targets[:1]:
        outputs.append("file " + t.path.text if t.path is not None else t.kind)
    if ir.output.print_headers:
        outputs.append("print response headers")
    if ir.output.write_out is not None:
        outputs.append("write-out")
    if ir.output.fail:
        outputs.append("fail on HTTP errors")
    lines.append(f"  Output        {', '.join(outputs) if outputs else 'response object only'}")
    lines.append(f"  Session       {'required' if ir.needs_session else 'not needed'}")

    section("Options (original order)")
    for n, opt in enumerate(ir.options, 1):
        value = f" {_shorten(opt.value.text, 70)}" if opt.value is not None else ""
        lines.append(f"  {n:>2}. {opt.spelling}{value}" + ("" if opt.spec.status == "supported" else f"  [{opt.spec.status}]"))
    if not ir.options:
        lines.append("  none")

    section("Referenced files")
    if not ir.files:
        lines.append("  none")
    for f in ir.files:
        lines.append(f"  {f.role}: {f.path.text if f.path is not None else '<stdin>'}")

    section("Unsupported options")
    if not ir.unsupported:
        lines.append("  none")
    for u in ir.unsupported:
        lines.append(f"  {u.spelling}{' ' + u.value.text if u.value is not None else ''}: {u.reason}")

    section(f"Diagnostics ({len(ir.diagnostics)})")
    lines.extend(format_diagnostics(ir.diagnostics, s, indent="  ") or ["  none"])
    return "\n".join(lines)


def format_diagnostics(diagnostics: Sequence[Diagnostic], style: Style, indent: str = "") -> list[str]:
    order = {"manual": 0, "warning": 1, "info": 2}
    out = []
    for d in sorted(diagnostics, key=lambda d: order.get(d.severity, 3)):
        tag = {"manual": style.red("MANUAL "), "warning": style.yellow("WARNING"), "info": style.dim("INFO   ")}.get(d.severity, d.severity)
        out.append(f"{indent}{tag} {d.code}: {d.message}")
    return out


CLIPBOARD_TOOLS: tuple[tuple[str, ...], ...] = (
    ("termux-clipboard-set",),
    ("wl-copy",),
    ("xclip", "-selection", "clipboard"),
    ("xsel", "--clipboard", "--input"),
    ("pbcopy",),
    ("clip.exe",),
    ("clip",),
)


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    import shutil

    for tool in CLIPBOARD_TOOLS:
        path = shutil.which(tool[0])
        if path is None:
            continue
        try:
            subprocess.run([path, *tool[1:]], input=text.encode("utf-8"), check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, f"copied with {tool[0]}"
        except (OSError, subprocess.SubprocessError):
            continue
    return False, "no working clipboard tool found (Termux: pkg install termux-api; Linux: install wl-clipboard, xclip or xsel)"


def needs_more_input(text: str, dialect: str) -> bool:
    stripped = text.rstrip()
    resolved = detect_dialect(text) if dialect == "auto" else dialect
    if resolved == "cmd" and stripped.endswith("^"):
        return True
    try:
        tokenize(text, dialect)
    except IncompleteInputError:
        return True
    except LexError:
        return False
    return False


def read_command(prompt: str, cont: str, dialect: str, input_fn: Callable[[str], str] = input) -> str:
    lines: list[str] = []
    first = True
    while True:
        line = input_fn(prompt if first else cont)
        if first and not line.strip():
            continue
        first = False
        lines.append(line)
        text = "\n".join(lines)
        if not needs_more_input(text, dialect):
            return text


def save_code(path: str, code: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(code)


def describe_backends(style: Style) -> str:
    lines = []
    for name in sorted(BACKENDS):
        cls = BACKENDS[name]
        lines.append(style.bold(name) + ("" if cls.packages == () else f"  ({', '.join(cls.packages)})") + ("  [async]" if cls.is_async else ""))
        lines.append(f"  {cls.description}")
        for limit in cls.limitations:
            lines.append(f"  - {limit}")
        lines.append("")
    return "\n".join(lines).rstrip("\n")


def interactive(args: argparse.Namespace, style: Style, input_fn: Callable[[str], str] = input, out: Any = None) -> int:
    out = out or sys.stdout
    backend = args.backend

    def say(text: str = "") -> None:
        print(text, file=out)

    say(style.cyan(BANNER))
    result: ConversionResult | None = None
    save_path = args.output or "converted.py"
    try:
        while True:
            if result is None:
                say()
                say("Paste your cURL command:")
                try:
                    text = read_command("> ", "… ", args.dialect, input_fn)
                except EOFError:
                    say()
                    return 0
                try:
                    result = convert(text, args.dialect, args.index, backend)
                except Curl2PyError as exc:
                    say(style.red("Error: ") + exc.render())
                    result = None
                    continue
                n = len(result.ir.warnings)
                say(style.green("Parsed successfully.") + (f" {n} warning(s) — choose [5] to view them." if n else ""))
            say()
            say("[1] Analyze")
            say("[2] Generate Python")
            say("[3] Copy generated code")
            say("[4] Save to .py")
            say("[5] View conversion warnings")
            say("[6] Exit")
            say("[7] Switch backend (current: " + backend + ")")
            say(style.dim("(type n to paste a new command)"))
            try:
                choice = input_fn("Select: ").strip().lower()
            except EOFError:
                say()
                return 0
            if choice == "1":
                say()
                say(analysis_report(result.ir, style))
            elif choice == "2":
                say()
                say(result.code.rstrip("\n"))
            elif choice == "3":
                ok, message = copy_to_clipboard(result.code)
                say(style.green(message) if ok else style.yellow(message))
            elif choice == "4":
                try:
                    answer = input_fn(f"File name [{save_path}]: ").strip()
                except EOFError:
                    say()
                    return 0
                path = answer or save_path
                try:
                    save_code(path, result.code)
                except OSError as exc:
                    say(style.red(f"Could not save: {exc}"))
                else:
                    save_path = path
                    say(style.green(f"Saved {len(result.code.splitlines())} lines to {path}"))
            elif choice == "5":
                say()
                lines = format_diagnostics(result.diagnostics, style)
                say("\n".join(lines) if lines else "No warnings.")
            elif choice == "6":
                return 0
            elif choice == "7":
                say("Available backends: " + ", ".join(sorted(BACKENDS)))
                try:
                    chosen = input_fn(f"Backend [{backend}]: ").strip()
                except EOFError:
                    say()
                    return 0
                if chosen:
                    if chosen not in BACKENDS:
                        say(style.yellow(f"Unknown backend {chosen!r}."))
                    else:
                        backend = chosen
                        result = None
            elif choice == "n":
                result = None
            else:
                say(style.yellow("Please choose 1-7."))
    except KeyboardInterrupt:
        say()
        say("Interrupted.")
        return 130


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or greater, got {value}")
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="curl2py", description="Convert cURL commands to Python requests code. Commands are parsed, never executed.")
    p.add_argument("-i", "--input", metavar="FILE", help="read the cURL command from FILE")
    p.add_argument("--stdin", action="store_true", help="read the cURL command from standard input")
    p.add_argument("-c", "--command", metavar="TEXT", help="convert the cURL command given as an argument")
    p.add_argument("-o", "--output", metavar="FILE", help="write the generated Python to FILE (interactive mode: default save path)")
    p.add_argument("-a", "--analyze", action="store_true", help="print the analysis report instead of Python code")
    p.add_argument("--dialect", choices=("auto", "posix", "cmd"), default="auto", help="shell quoting rules (default: auto-detect)")
    p.add_argument("--index", type=_non_negative_int, default=0, metavar="N", help="which curl command to convert when the input holds several (0-based)")
    p.add_argument("--backend", choices=sorted(BACKENDS), default="requests", metavar="BACKEND", help=f"HTTP client to generate code for (default: requests); choices: {', '.join(sorted(BACKENDS))}")
    p.add_argument("--list-backends", action="store_true", help="list available backends and their limitations, then exit")
    p.add_argument("--strict", action="store_true", help="exit with status 3 instead of converting when there are warnings")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    p.add_argument("--quiet", action="store_true", help="do not print warnings in non-interactive mode")
    p.add_argument("--version", action="version", version=f"curl2py {__version__}")
    return p


def read_source(args: argparse.Namespace) -> str | None:
    if args.command is not None:
        return args.command
    if args.input is not None:
        if args.input == "-":
            return sys.stdin.read()
        with open(args.input, "r", encoding="utf-8", errors="surrogateescape") as handle:
            return handle.read()
    if args.stdin:
        return sys.stdin.read()
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    style = Style(color_enabled(sys.stdout, args.no_color))
    err_style = Style(color_enabled(sys.stderr, args.no_color))
    if args.list_backends:
        print(describe_backends(style))
        return 0
    try:
        try:
            text = read_source(args)
        except OSError as exc:
            print(f"curl2py: cannot read input: {exc}", file=sys.stderr)
            return 2
        if text is None:
            if sys.stdin.isatty():
                return interactive(args, style)
            text = sys.stdin.read()
        try:
            result = convert(text, args.dialect, args.index, args.backend)
        except Curl2PyError as exc:
            print(err_style.red("error: ") + exc.render(), file=sys.stderr)
            return 1
        if args.strict and result.ir.warnings:
            for line in format_diagnostics(result.ir.warnings, err_style):
                print(line, file=sys.stderr)
            print("curl2py: --strict: refusing to emit code because of the warnings above", file=sys.stderr)
            return 3
        if args.analyze:
            print(analysis_report(result.ir, style))
            return 0
        if args.output:
            try:
                save_code(args.output, result.code)
            except OSError as exc:
                print(f"curl2py: cannot write {args.output}: {exc}", file=sys.stderr)
                return 2
            print(f"wrote {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(result.code)
        if not args.quiet:
            for line in format_diagnostics([d for d in result.diagnostics if d.severity != "info"], err_style):
                print(line, file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
