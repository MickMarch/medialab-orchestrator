"""The address of the web UI at home, which people type by hand."""

import re
from ipaddress import AddressValueError, IPv4Address

# The port docker-compose.yml publishes the web UI on.
WEB_UI_PORT = 8081
_MAX_PORT = 65535
_ADDRESS = re.compile(
    r"(?:(?P<scheme>https?)://)?(?P<host>[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::(?P<port>\d{1,5}))?/?",
    re.IGNORECASE,
)
_ONLY_NUMBERS = re.compile(r"[\d.]+")
_THIS_COMPUTER = re.compile(r"localhost|127\..*|0\.0\.0\.0", re.IGNORECASE)


def complete_web_address(text: str) -> str:
    """``192.168.1.20`` becomes ``http://192.168.1.20:8081``. Only a name with
    ``http://`` in front may go without a port. ``ValueError`` carries the reason."""
    found = _ADDRESS.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"Write it like http://192.168.1.20:{WEB_UI_PORT}.")
    host, scheme, port = found["host"].lower(), found["scheme"], found["port"]
    if _THIS_COMPUTER.fullmatch(host):
        raise ValueError(f"{host} only works on the computer itself.")
    is_number = _ONLY_NUMBERS.fullmatch(host) is not None
    if is_number:
        try:
            IPv4Address(host)
        except AddressValueError as error:
            raise ValueError(f"{host} is not a full address, like 192.168.1.20.") from error
    if port is None and (scheme is None or is_number):
        port = str(WEB_UI_PORT)
    if port is not None and not 0 < int(port) <= _MAX_PORT:
        raise ValueError(f"{port} is not a port.")
    return f"{(scheme or 'http').lower()}://{host}{f':{int(port)}' if port else ''}"
