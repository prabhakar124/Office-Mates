"""Why a file could not be parsed. All permanent: re-reading the same bytes cannot help.

The codes and messages are shown in the Knowledge Hub, so they say what the user can do
and never include parser internals (those go to the logs).
"""

from __future__ import annotations

from officemates.ingestion.errors import PermanentIngestionError


class UnsupportedFileTypeError(PermanentIngestionError):
    code = "unsupported-file-type"
    detail = "This file type is not supported. Upload a PDF, Word (.docx), Markdown or text file."


class UnreadableFileError(PermanentIngestionError):
    code = "unreadable-file"
    detail = "The file appears to be damaged or is not the type it claims to be."


class EncryptedFileError(PermanentIngestionError):
    code = "encrypted-file"
    detail = "The file is password-protected or encrypted. Remove the protection and upload again."


class MacrosNotAllowedError(PermanentIngestionError):
    code = "macros-not-allowed"
    detail = "The file contains macros. Save it as a regular .docx without macros and upload again."


class TooManyPagesError(PermanentIngestionError):
    code = "too-many-pages"
    detail = "The document has more pages than allowed."


class FileTooLargeError(PermanentIngestionError):
    """Too much content once unpacked (a zip bomb, or simply far too much text)."""

    code = "file-too-large"
    detail = "The document contains more content than can be processed."


class NoTextFoundError(PermanentIngestionError):
    code = "no-text-found"
    detail = (
        "No readable text was found. Scanned documents are not supported yet: upload a "
        "version with selectable text."
    )
