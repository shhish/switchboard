"""Closed monitoring settings and private delivery references; no inline credentials."""

import math
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from .auth import loopback_host
from .netrules import RFC1918_NETWORKS

DEFAULT_MONITOR = {
    "enabled": False,
    "interval_s": 60,
    "failures_before_alert": 2,
    # A probe that only times out is usually a stalled Mac (swap, simulator boots,
    # VMAF runs), not a dead service; it must stay silent this many cycles first.
    "slow_failures_before_alert": 10,
    "reminder_hours": 6,
    # Storage incidents last days; repeat their notices at most daily.
    "storage_reminder_hours": 24,
    "recovery_alerts": True,
    "privacy_volumes": [],
    "privacy_log_detail": False,
    "privacy_reset": {"enabled": False},
    # Restart a hung service (restart: true in services) once its outage is confirmed.
    "auto_restart": {"enabled": False},
    "alert_cards": {},
}


def monitor_settings(value):
    if not isinstance(value, dict) or set(value) - (
        DEFAULT_MONITOR.keys() | {"heartbeat_url_file"}
    ):
        raise ValueError("Invalid monitor fields")
    result = {**DEFAULT_MONITOR, **value}
    for key in ("enabled", "recovery_alerts", "privacy_log_detail"):
        if type(result[key]) is not bool:
            raise ValueError("Monitor flags must be boolean")
    for key, maximum in (
        ("interval_s", 86400),
        ("failures_before_alert", 1000),
        ("slow_failures_before_alert", 1000),
    ):
        if type(result[key]) is not int or not 1 <= result[key] <= maximum:
            raise ValueError("Invalid monitor interval or threshold")
    for key in ("reminder_hours", "storage_reminder_hours"):
        hours = result[key]
        if type(hours) not in (int, float) or not 0 < hours <= 8760 or not math.isfinite(hours):
            raise ValueError("Invalid reminder interval")
    if "heartbeat_url_file" in result:
        path = result["heartbeat_url_file"]
        if (
            not isinstance(path, str)
            or not Path(path).is_absolute()
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
        ):
            raise ValueError("Heartbeat secret path must be absolute")
    volumes = result["privacy_volumes"]
    if (
        not isinstance(volumes, list)
        or len(volumes) > 16
        or any(
            not isinstance(path, str)
            or not 1 <= len(path) <= 1024
            or not Path(path).is_absolute()
            or Path(path).parent == Path(path)
            or ".." in Path(path).parts
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
            for path in volumes
        )
    ):
        raise ValueError("Privacy volumes must be distinct absolute volume roots (up to 16)")
    volumes = [str(Path(path)) for path in volumes]
    if len(set(volumes)) != len(volumes):
        raise ValueError("Privacy volumes must be distinct")
    result["privacy_volumes"] = volumes
    reset = result["privacy_reset"]
    if (
        not isinstance(reset, dict)
        or set(reset) - {"enabled", "client", "card"}
        or type(reset.get("enabled", False)) is not bool
    ):
        raise ValueError("Invalid privacy reset settings")
    from .auth import valid_client

    if "client" in reset and (not valid_client(reset["client"]) or reset["client"] == "owner"):
        raise ValueError("Privacy reset requires an existing non-owner client")
    if "card" in reset and (
        not isinstance(reset["card"], str)
        or len(reset["card"]) > 240
        or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?#[1-9][0-9]*", reset["card"])
    ):
        raise ValueError("Privacy reset card must be repo#number or owner/repo#number")
    if reset.get("enabled") and not {"client", "card"} <= reset.keys():
        raise ValueError("Enabled privacy reset requires a client and card")
    cards = result["alert_cards"]
    if not isinstance(cards, dict) or (cards and set(cards) != {"repo"}):
        raise ValueError("Alert cards require only repo")
    if cards:
        from .gitea import SLUG

        if not isinstance(cards["repo"], str) or not re.fullmatch(
            SLUG + r"(?:/" + SLUG + r")?", cards["repo"]
        ):
            raise ValueError("Alert card repo must be repo or owner/repo")
    result["alert_cards"] = dict(cards)
    result["privacy_reset"] = {"enabled": False, **reset}
    auto = result["auto_restart"]
    if (
        not isinstance(auto, dict)
        or set(auto) - {"enabled", "client"}
        or type(auto.get("enabled", False)) is not bool
    ):
        raise ValueError("Invalid auto restart settings")
    if "client" in auto and (not valid_client(auto["client"]) or auto["client"] == "owner"):
        raise ValueError("Auto restart requires an existing non-owner client")
    if auto.get("enabled") and "client" not in auto:
        raise ValueError("Enabled auto restart requires a client")
    result["auto_restart"] = {"enabled": False, **auto}
    return result


def heartbeat_url(value):
    # Apply the probe URL contract, then narrow it to native net.probe's RFC1918 IPv4.
    import ipaddress

    from .config import validate_probes

    try:
        validate_probes([{"name": "heartbeat", "url": value}])
        parsed = urlsplit(value)
        if len(quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")) > 200:
            raise ValueError
        address = ipaddress.IPv4Address(parsed.hostname)
        if not any(address in network for network in RFC1918_NETWORKS):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Invalid heartbeat target") from None
    return value


def alert_settings(value):
    if not isinstance(value, dict) or set(value) - {
        "ntfy",
        "webhook",
        "email",
        "allowed_hosts",
        "allowed_smtp_hosts",
    }:
        raise ValueError("Invalid alert fields; use secret FILE paths")
    result = {"allowed_hosts": ["ntfy.sh"], "allowed_smtp_hosts": ["smtp.gmail.com"], **value}
    for key in ("allowed_hosts", "allowed_smtp_hosts"):
        hosts = result[key]
        if not isinstance(hosts, list) or any(
            not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]{1,253}", host)
            for host in hosts
        ):
            raise ValueError("Invalid alert host allowlist")
    for channel, fields in {
        "ntfy": {"url_file"},
        "webhook": {"url", "token_file"},
        "email": {
            "host",
            "port",
            "starttls",
            "username_file",
            "password_file",
            "from_file",
            "to_file",
        },
    }.items():
        if channel not in result:
            continue
        settings = result[channel]
        if not isinstance(settings, dict) or set(settings) != fields:
            raise ValueError("Invalid alert channel fields; use secret FILE paths")
        settings = dict(settings)
        if channel == "webhook":
            webhook_url(settings["url"])
        for key in fields:
            if key.endswith("_file"):
                path = settings[key]
                if (
                    not isinstance(path, str)
                    or not path.strip()
                    or not Path(path).expanduser().is_absolute()
                ):
                    raise ValueError("Alert secret paths must be absolute")
                settings[key] = str(Path(path).expanduser())
        if channel == "email" and (
            settings["host"] not in result["allowed_smtp_hosts"]
            or type(settings["port"]) is not int
            or not 1 <= settings["port"] <= 65535
            or settings["starttls"] is not True
        ):
            raise ValueError("SMTP requires an allowlisted host and STARTTLS")
        result[channel] = settings
    return result


def webhook_url(value):
    if isinstance(value, str) and not any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "?#\\" for c in value
    ):
        try:
            parsed = urlsplit(value)
            if parsed.scheme in ("http", "https") and loopback_host(parsed.netloc):
                return value
        except ValueError:
            pass
    raise ValueError("Alert webhook URL must use HTTP(S) and a literal loopback IP")


def ntfy_url(value, settings):
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname in settings["allowed_hosts"]
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and "?" not in value
            and "#" not in value
            and "\\" not in value
            and not any(c.isspace() or ord(c) < 32 for c in value)
            and (parsed.port is None or 1 <= parsed.port <= 65535)
            and len(parsed.path) > 1
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("ntfy requires an allowlisted HTTPS topic URL")
    return value
