"""Keep secrets out of log files and console output."""
import logging
import re

# key=value / "key": "value" pairs whose key names a secret.
_PAIR = re.compile(
    r"""(?ix)
    (["']?(?:mpin|totp(?:_secret)?|consumer_key|access_token|session_token|sessiontoken|
        jwt|authorization|password|secret|api_key)["']?\s*[:=]\s*)
    (["']?)[^\s,"'}\]]+
    """
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/]+=*")


def redact_text(text: str, secrets=()) -> str:
    for value in secrets:
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    # Bearer/Basic first: otherwise "Authorization: Bearer <token>" would mask the word "Bearer"
    # and leave the token itself behind.
    text = _BEARER.sub(lambda m: f"{m.group(1)} ***", text)
    return _PAIR.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


class RedactFilter(logging.Filter):
    """Masks known secret values (looked up at log time) and secret-looking key/value pairs."""

    def __init__(self, secrets_provider=lambda: ()):
        super().__init__()
        self._provider = secrets_provider

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        try:
            secrets = [s for s in self._provider() if s]
        except Exception:  # noqa: BLE001
            secrets = []
        record.msg, record.args = redact_text(message, secrets), ()
        return True
