from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlsplit


class IntakeError(ValueError):
    pass


def _configured_origin(env_name: str = "EVAL_FILE_BASE_URL") -> tuple[str, int, str]:
    base = os.getenv(env_name, "http://127.0.0.1:8765").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "http" or not parsed.hostname:
        raise IntakeError("local_file_server_configuration_invalid")
    return parsed.hostname.casefold(), parsed.port or 80, parsed.path.rstrip("/")


def validate_file_url(url: str) -> str:
    """Validate exact configured local origin and path before any network access."""
    host, port, base_path = _configured_origin()
    try:
        parsed = urlsplit(url)
        candidate_port = parsed.port or (80 if parsed.scheme == "http" else 443)
    except ValueError as exc:
        raise IntakeError("invalid_file_url") from exc
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.hostname
        or parsed.hostname.casefold() != host
        or candidate_port != port
        or parsed.fragment
        or parsed.query
    ):
        raise IntakeError("file_url_not_allowlisted")
    if base_path and not (
        parsed.path == base_path or parsed.path.startswith(base_path + "/")
    ):
        raise IntakeError("file_url_path_not_allowlisted")
    _validate_local_dns(host, port)
    return url


def _validate_local_dns(
    host: str,
    port: int,
    allowed_hosts: set[str] | None = None,
) -> list[str]:
    if allowed_hosts is None:
        allowed_hosts = {
            item.strip().casefold()
            for item in os.getenv(
                "EVAL_FILE_ALLOWED_HOSTS", "127.0.0.1,localhost"
            ).split(",")
            if item.strip()
        }
    if host not in allowed_hosts:
        raise IntakeError("file_server_host_not_allowlisted")
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise IntakeError("file_server_dns_failed") from exc
    addresses = sorted({entry[4][0] for entry in answers})
    if not addresses:
        raise IntakeError("file_server_dns_empty")
    for raw_address in addresses:
        address = ipaddress.ip_address(raw_address.split("%", 1)[0])
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise IntakeError("file_server_address_not_allowed")
        if not (address.is_loopback or address.is_private):
            raise IntakeError("file_server_address_not_local")
        if (
            address.is_private
            and not address.is_loopback
            and host in {"localhost", "127.0.0.1", "::1"}
        ):
            raise IntakeError("file_server_dns_changed")
    return addresses


def pinned_destination(url: str) -> tuple[str, int, str, str]:
    """Return a previously validated URL plus a vetted DNS answer for pinned HTTP."""
    validate_file_url(url)
    parsed = urlsplit(url)
    internal_base = os.getenv("EVAL_FILE_INTERNAL_BASE_URL", "").rstrip("/")
    if internal_base:
        target_origin = _configured_origin("EVAL_FILE_INTERNAL_BASE_URL")
        host, port, base_path = target_origin
        path = parsed.path
        if base_path and not (path == base_path or path.startswith(base_path + "/")):
            raise IntakeError("file_url_path_not_allowlisted")
        allowed = {
            item.strip().casefold()
            for item in os.getenv("EVAL_FILE_INTERNAL_ALLOWED_HOSTS", "").split(",")
            if item.strip()
        }
        addresses = _validate_local_dns(host, port, allowed)
        return host, port, addresses[0], path
    host = parsed.hostname or ""
    port = parsed.port or 80
    addresses = _validate_local_dns(host.casefold(), port)
    return host, port, addresses[0], parsed.path
