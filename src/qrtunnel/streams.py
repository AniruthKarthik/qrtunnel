"""HTTP request body framing."""

import re


class RequestBodyError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def body_length(headers, maximum, *, required=True):
    if headers.get("Transfer-Encoding") is not None:
        raise RequestBodyError(400, "Unsupported request body framing")
    if hasattr(headers, "get_all") and len(headers.get_all("Content-Length", [])) > 1:
        raise RequestBodyError(400, "Multiple Content-Length headers")
    raw = headers.get("Content-Length")
    if raw is None:
        if required:
            raise RequestBodyError(411, "Length Required")
        return 0
    if not re.fullmatch(r"[0-9]+", raw):
        raise RequestBodyError(400, "Invalid Content-Length")
    digits = raw.lstrip("0") or "0"
    ceiling = str(maximum)
    if (len(digits), digits) > (len(ceiling), ceiling):
        raise RequestBodyError(413, "Request body exceeds the allowed size")
    return int(digits)


def read_body(stream, headers, maximum, *, required=True):
    length = body_length(headers, maximum, required=required)
    body = stream.read(length)
    if len(body) != length:
        raise RequestBodyError(400, "Incomplete request body")
    return body
