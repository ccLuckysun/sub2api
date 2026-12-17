"""Safe diagnostics for the operator and future CLI."""

from ipaddress import IPv4Address
import re

_PEM = re.compile(r"-----BEGIN [^\r\n]+?-----.*?-----END [^\r\n]+?-----", re.S)
_SECRET = re.compile(
    r"(?i:Bearer\s+\S+|token[\"']?\s*[:=]\s*[\"']?(?:Bearer\s+)?\S+)"
    r"|sk-[A-Za-z0-9_-]+|AGE-SECRET-KEY-1[A-Z0-9]+"
    r"|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*"
)
_IP = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")


def redact_sensitive(text: str) -> str:
    def redact_ip(match: re.Match[str]) -> str:
        try:
            if IPv4Address(match[0]).is_global:
                return "[REDACTED-PUBLIC-IP]"
        except ValueError:
            pass
        return match[0]

    text = _PEM.sub("[REDACTED-PEM]", text)
    return _IP.sub(redact_ip, _SECRET.sub("[REDACTED-SECRET]", text))


class OpsError(Exception):
    code: str
    message: str
    hint: str

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        self.code = code
        self.message = redact_sensitive(message)
        self.hint = redact_sensitive(hint)
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message + (f" 提示：{self.hint}" if self.hint else "")


class PrivilegeError(OpsError):
    pass


class ConfigIsolationError(OpsError):
    pass


class TunnelError(OpsError):
    pass


class IdentityMismatchError(OpsError):
    pass


class LauncherError(OpsError):
    pass


class ForwardError(OpsError):
    pass


class AuditError(OpsError):
    pass


class BuildError(OpsError):
    pass


class DistributeError(OpsError):
    pass


class ReleaseError(OpsError):
    pass
