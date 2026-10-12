from typing import Any


class AiosError(Exception):
    def __init__(self, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def as_dict(self):
        return {"code": self.code, "message": self.message, "details": self.details}


def require(condition, code, message):
    if not condition:
        raise AiosError(code, message)


def text(value, name, maximum=4096):
    require(isinstance(value, str) and 0 < len(value) <= maximum,
            "INVALID_ARGUMENT", f"{name} must be a nonempty string (max {maximum})")
    return value


def integer(value, name, minimum, maximum):
    require(type(value) is int and minimum <= value <= maximum,
            "INVALID_ARGUMENT", f"{name} must be an integer in [{minimum}, {maximum}]")
    return value
