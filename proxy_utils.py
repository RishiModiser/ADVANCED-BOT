"""Proxy parsing helpers shared by the desktop application."""

import logging
from typing import Dict


def parse_proxy(proxy_string: str) -> Dict[str, str]:
    """Parse a proxy into a Playwright proxy configuration.

    Supported formats are ``username:password@host:port``,
    ``host:port:username:password`` and plain ``host:port`` (no auth).
    The port must be an integer in 1-65535.

    Only ``host:port`` is ever logged. The raw proxy string (which may
    contain credentials) is never logged and never included in raised
    error messages.
    """
    proxy_string = proxy_string.strip()
    if not proxy_string:
        raise ValueError("Empty proxy string")

    username = password = None
    try:
        if "@" in proxy_string:
            auth, address = proxy_string.split("@", 1)
            username, password = auth.split(":", 1)
            host, port_text = address.rsplit(":", 1)
        else:
            parts = proxy_string.split(":")
            if len(parts) == 2:
                # Plain host:port, no auth.
                host, port_text = parts
            elif len(parts) == 4:
                host, port_text, username, password = parts
            else:
                raise ValueError("unsupported proxy format")
    except ValueError as exc:
        raise ValueError("Unable to parse proxy string") from exc

    if not host:
        raise ValueError("Unable to parse proxy string: missing host")
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        raise ValueError("Unable to parse proxy string: port must be numeric") from None
    if not 1 <= port <= 65535:
        raise ValueError("Unable to parse proxy string: port out of range (1-65535)")
    if username is not None and not username:
        raise ValueError("Unable to parse proxy string: missing username")

    proxy_config = {"server": f"http://{host}:{port}"}
    if username is not None:
        proxy_config["username"] = username
        proxy_config["password"] = password or ""
    logging.info("Proxy parsed successfully: %s:%s", host, port)
    return proxy_config
