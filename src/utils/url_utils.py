import re

def redact_url(url: str) -> str:
    """Mask credentials and tokens in a stream URL before logging it."""
    url = re.sub(r"(://[^:/@]+):([^@]+)@", r"\1:***@", url)  # user:pass@ -> user:***@
    # mask secret-looking query params: token=, wowzatoken=, sessionId=, userUUID=, ...
    url = re.sub(r"(?i)([?&][^=&#\s]*(?:token|session|uuid)[^=&#\s]*=)[^&#\s]+", r"\1***", url)
    return url
