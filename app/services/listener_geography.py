"""Resolve coarse geography locally while parsing one Icecast poll."""
import ipaddress
from contextlib import contextmanager
from pathlib import Path

from flask import current_app


@contextmanager
def geography_lookup():
    path = current_app.config.get("ICECAST_GEOIP_DATABASE") or Path(
        current_app.instance_path, "analytics", "GeoLite2-City.mmdb"
    )
    try:
        import maxminddb
    except ImportError:
        yield None
        return
    try:
        reader = maxminddb.open_database(str(path))
    except (OSError, ValueError, maxminddb.InvalidDatabaseError):
        yield None
        return

    def lookup(value):
        try:
            address = ipaddress.ip_address(value)
            address = getattr(address, "ipv4_mapped", None) or address
            if not address.is_global or address.is_multicast:
                return None, None
            record = reader.get(str(address)) or {}
        except (ValueError, OSError, maxminddb.InvalidDatabaseError):
            return None, None
        country = (record.get("country") or {}).get("iso_code")
        subdivisions = record.get("subdivisions") or []
        region = subdivisions[0].get("iso_code") if subdivisions else None
        return country, f"{country}-{region}" if country and region else None

    try:
        yield lookup
    finally:
        reader.close()
