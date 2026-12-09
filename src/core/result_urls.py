"""Origin/path-boundary rewriting, matching Leo2API result delivery semantics."""
import json
from urllib.parse import urlsplit, urlunsplit


def _endpoint(value):
    if not isinstance(value, str) or len(value) > 2000:
        raise ValueError("Invalid result URL mapping endpoint")
    p = urlsplit(value.strip())
    if (p.scheme not in {"http", "https"} or not p.hostname or p.username is not None
            or p.password is not None or p.query or p.fragment):
        raise ValueError("URL mappings require HTTP(S) URLs without credentials, query or fragment")
    port = p.port
    host = p.hostname.lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (443 if p.scheme == "https" else 80):
        host += f":{port}"
    return urlunsplit((p.scheme, host, p.path.rstrip("/"), "", ""))


def normalize_rewrite_map(value):
    mapping = json.loads(value or "{}") if isinstance(value, str) else value
    if not isinstance(mapping, dict) or len(mapping) > 100:
        raise ValueError("Result URL mappings must be a JSON object with at most 100 entries")
    return {_endpoint(source): _endpoint(target) for source, target in mapping.items()}


def rewrite_result_url(url, mapping):
    mappings = normalize_rewrite_map(mapping)
    try:
        p = urlsplit(url)
        origin = _endpoint(urlunsplit((p.scheme, p.netloc, "", "", "")))
    except ValueError:
        return url
    for source, target in sorted(mappings.items(), key=lambda item: len(urlsplit(item[0]).path), reverse=True):
        s, t = urlsplit(source), urlsplit(target)
        if origin != urlunsplit((s.scheme, s.netloc, "", "", "")):
            continue
        if s.path and p.path != s.path and not p.path.startswith(s.path + "/"):
            continue
        return urlunsplit((t.scheme, t.netloc, t.path + p.path[len(s.path):], p.query, p.fragment))
    return url
