"""Which files the chat knows, by their bytes: images, PDF and plain text (v4.7, #3480).

A text is judged while it arrives, and only a few characters of it are kept. The first problem in the file decides, so
the size of the pieces changes no answer. No error quotes the file.
"""
import codecs
import re
from typing import Literal, get_args

from app.services.agent_bridge.attachments import IMAGE_HEAD_BYTES, image_type

FileKind = Literal["image", "pdf", "text"]
EVERY_KIND: frozenset[FileKind] = frozenset(get_args(FileKind))
# What a caller can declare, with the kind and the file extension.
CONTENT_TYPES: dict[str, tuple[FileKind, str]] = {
    "image/png": ("image", "png"), "image/jpeg": ("image", "jpg"), "image/gif": ("image", "gif"),
    "image/webp": ("image", "webp"), "application/pdf": ("pdf", "pdf"), "text/plain": ("text", "txt"),
    "text/markdown": ("text", "md"), "text/csv": ("text", "csv"), "application/json": ("text", "json"),
}

_IMAGES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_PDF = re.compile(rb"%PDF-[12]\.[0-9]")
# A terminal can obey a control character. The tags and the marks for the direction of writing are invisible, so the
# owner would pass on something that they cannot see. Allowed: tab, line feed, form feed and carriage return.
_UNSAFE = re.compile("[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")
_BYTE_ORDER_MARK = "\ufeff"
_WEB_PAGE = ("<!doctype html", "<html")
_COMMENT = "<!--"


class ImageRefused(Exception):
    """This is no file that the caller takes. ``code``: file_empty, file_too_large, file_wrong_type, file_not_utf8
    or file_unsafe_characters."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def declared_kind(mime_type: object) -> FileKind | None:
    """The kind of a file by the type that somebody says it has, or None for a file that the chat does not take."""
    kind = mime_type.partition(";")[0].strip().lower() if isinstance(mime_type, str) else ""
    if kind in _IMAGES:
        return "image"
    if kind == "application/pdf":
        return "pdf"
    return "text" if kind == "application/json" or kind.startswith("text/") and kind != "text/html" else None


def file_type(head: bytes) -> tuple[FileKind, str, str]:
    """The kind, the type and the file extension by the first bytes. "text" only means: no image and no PDF."""
    if image := image_type(head):
        return "image", *image
    if _PDF.match(head):
        return "pdf", "application/pdf", "pdf"
    return "text", "text/plain", "txt"


class FileCheck:
    """Whether a file has one of the allowed kinds. ``add`` and ``finish`` raise ``ImageRefused``.

    With a ``content_type``, one of ``CONTENT_TYPES``, the bytes must agree with it. It names the format of a text,
    which the bytes do not tell.
    """

    def __init__(self, allowed: frozenset[FileKind], content_type: str | None = None) -> None:
        self._allowed, self._declared = allowed, content_type
        self._head = b""
        self._found: tuple[FileKind, str, str] | None = None
        self._text = _TextCheck()

    def add(self, piece: bytes) -> None:
        if self._found is None:
            self._head += piece
            if len(self._head) < IMAGE_HEAD_BYTES:
                return
            piece = self._decide()
        if self._found[0] == "text":
            self._text.add(piece)

    def finish(self) -> tuple[str, str]:
        """The type and the file extension of the complete file."""
        rest = self._decide() if self._found is None else b""
        kind, mime_type, extension = self._found
        if kind == "text":
            self._text.add(rest, last=True)
        return mime_type, extension

    def _decide(self) -> bytes:
        """It returns the bytes that no check of a text has seen."""
        found, head, self._head = file_type(self._head), self._head, b""
        if found[0] not in self._allowed:
            raise ImageRefused("file_wrong_type")
        if self._declared is not None:
            kind, extension = CONTENT_TYPES[self._declared]
            if kind != found[0] or (kind != "text" and self._declared != found[1]):
                raise ImageRefused("file_wrong_type")
            found = kind, self._declared, extension
        self._found = found
        return head


class _TextCheck:
    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._started = False  # a character other than the byte order mark
        self._start: str | None = ""  # what can still become the start of a web page. None: it is no web page
        self._in_comment = False

    def add(self, piece: bytes, *, last: bool = False) -> None:
        try:
            text, broken = self._decoder.decode(piece, last), False
        except UnicodeDecodeError as error:
            text, broken = error.object[:error.start].decode(), True
        unsafe = _UNSAFE.search(text)
        self._look_for_web_page(text[:unsafe.start()] if unsafe else text)
        # Outside of the ``except``: that error holds the bytes of the file.
        if unsafe:
            raise ImageRefused("file_unsafe_characters")
        if broken:
            raise ImageRefused("file_not_utf8")
        if last and not self._started:
            raise ImageRefused("file_empty")

    def _look_for_web_page(self, text: str) -> None:
        """A web page can start with spaces and comments. The end of a long comment is looked for piece by piece."""
        if not self._started:
            text = text.lstrip(_BYTE_ORDER_MARK)
            self._started = bool(text)
        if self._start is None:
            return
        rest = self._start + text
        while True:
            if self._in_comment:
                _, end, after = rest.partition("-->")
                if not end:
                    self._start = rest[-2:]
                    return
                self._in_comment, rest = False, after
            rest = rest.lstrip()
            if not rest.startswith(_COMMENT):
                break
            self._in_comment, rest = True, rest[2:]  # "<!-->" is a complete comment for a browser
        start = rest[:len(_WEB_PAGE[0])].lower()
        if start.startswith(_WEB_PAGE):
            raise ImageRefused("file_wrong_type")
        self._start = rest if any(mark.startswith(start) for mark in (*_WEB_PAGE, _COMMENT)) else None
