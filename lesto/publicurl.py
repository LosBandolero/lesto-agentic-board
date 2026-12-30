"""LESTO_PUBLIC_URL, read as a statement about who can reach this server (TKT-296, ADR-0017 §6).

Pure functions, no I/O and no DNS: the server computes its settings from them at import, before the bind.

A public URL is one of five kinds:
  none        the setting is unset or empty
  loopback    its host is localhost, a *.localhost name or a loopback address, written literally
  tailnet     its host ends in .ts.net (`tailscale serve`: only this tailnet's devices arrive)
  public      any other host: a domain, a LAN name, a LAN or public address
  unreadable  set, but not an http(s) URL with a host

"public" and "unreadable" make the instance fail closed: accounts are required from the first start, before any
user exists. Names are never resolved: a server's own public name often resolves to 127.0.0.1 on that server
(/etc/hosts), and that must not turn the instance token-free.
"""
import ipaddress
import re
from urllib.parse import urlsplit

NONE, LOOPBACK, TAILNET, PUBLIC, UNREADABLE = "none", "loopback", "tailnet", "public", "unreadable"
FAIL_CLOSED = (PUBLIC, UNREADABLE)
TAILNET_SUFFIX = ".ts.net"
DEFAULT_PORTS = {"http": 80, "https": 443}
_SHAPE = re.compile(r"https?://[^\s/?#]+(/[^\s?#]*)?")


def parse(value):
    """(url without a trailing slash, scheme, host, port or None) for an http(s) URL with a host; else None.
    The host is lower case without a trailing dot or IPv6 brackets."""
    v = (value or "").strip().rstrip("/")
    if not _SHAPE.fullmatch(v):
        return None
    try:
        parts = urlsplit(v)
        host, port = parts.hostname, parts.port
    except ValueError:  # a port that is not a number, an unclosed [
        return None
    host = (host or "").rstrip(".")
    if not host:
        return None
    return v, parts.scheme, host, port


def split_host(value):
    """(host, port or None) of a Host header value or a URL's netloc: "name", "name:port", "[::1]:port". The host
    is lower case without a trailing dot or IPv6 brackets; ("", None) when there is none. A port that is not a
    number in 1..65535 is -1, which equals no real port."""
    v = (value or "").strip().lower()
    port = None
    if v.startswith("["):  # IPv6 literal
        host, _, rest = v[1:].partition("]")
        if rest:
            port = rest[1:] if rest.startswith(":") else "?"
    elif v.count(":") == 1:
        host, port = v.split(":", 1)
    else:
        host = v
    if port is not None:
        port = int(port) if port.isascii() and port.isdigit() and 0 < int(port) < 65536 else -1
    return host.rstrip("."), port


def origin(value):
    """(scheme, host, port) of an Origin header value or an http(s) URL, the port filled in from the scheme's
    default; None for anything else ("null", another scheme, userinfo, a port that is not a number)."""
    parsed = parse(value)
    if parsed is None or "@" in urlsplit(parsed[0]).netloc:
        return None
    _, scheme, host, port = parsed
    scheme = scheme.lower()
    return scheme, host, port or DEFAULT_PORTS[scheme]


def same_origin(origin_value, host_header, scheme, public, host_allowed):
    """Whether an Origin header names this site (TKT-258, ADR-0017 §5): scheme, host and port, not the host alone.

    True when it equals the origin of LESTO_PUBLIC_URL (`public`, as origin() gives it, or None), or when its host
    is on the allow-list (`host_allowed`) and its scheme and port are the request's own: `scheme` is what the
    browser used as far as the server can know (the caller decides; X-Forwarded-Proto is never trusted), the port is the Host header's, or the scheme's default without one."""
    found = origin(origin_value)
    if found is None:
        return False
    if public is not None and found == public:
        return True
    port = split_host(host_header)[1]
    return (found[0] == scheme and found[2] == (DEFAULT_PORTS[scheme] if port is None else port)
            and host_allowed(found[1]))


def literal_loopback(host):
    """True for localhost, a *.localhost name (RFC 6761) and a loopback address. Never resolves a name."""
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def is_tailnet(host):
    return (host or "").lower().rstrip(".").endswith(TAILNET_SUFFIX)


def kind(raw):
    """Which of the five kinds the setting's raw value is."""
    if not (raw or "").strip():
        return NONE
    parsed = parse(raw)
    if parsed is None:
        return UNREADABLE
    host = parsed[2]
    if literal_loopback(host):
        return LOOPBACK
    return TAILNET if is_tailnet(host) else PUBLIC


def broad_proxies(networks):
    """The trusted-proxy networks that are not loopback and are wider than a /24 (IPv6: a /64): far more addresses
    than a proxy has, so most likely a typo. Any address in them could name any client in X-Forwarded-For."""
    out = []
    for net in networks:
        if net.is_loopback:
            continue
        if net.prefixlen < (24 if net.version == 4 else 64):
            out.append(str(net))
    return out
