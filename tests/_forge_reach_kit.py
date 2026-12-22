import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path

_ADDRESSES = {
    ("gitlab.com", "ipv4"): "172.65.251.78",
    ("gitlab.com", "ipv6"): "2606:4700:90::f22e",
    ("slack.com", "ipv4"): "54.230.1.2",
}


@dataclass(frozen=True)
class Reach:
    """One line the probe would have written."""

    host: str = "gitlab.com"
    port: int = 443
    family: str = "ipv4"
    outcome: str = "ok"
    errno: int | None = None
    vantage: str = "vm"
    ago: dt.timedelta = dt.timedelta(minutes=1)
    flows: int | None = None


def write_reach(directory: Path, reach: Reach, *, now: dt.datetime | None = None) -> None:
    taken_at = (now or dt.datetime.now(dt.UTC)) - reach.ago
    line = {
        "at": taken_at.isoformat(),
        "vantage": reach.vantage,
        "host": reach.host,
        "port": reach.port,
        "address": _ADDRESSES.get((reach.host, reach.family), "203.0.113.9"),
        "family": reach.family,
        "outcome": reach.outcome,
        "errno": reach.errno,
        "connect_ms": 5000 if reach.outcome == "timeout" else 3,
        "flows": reach.flows,
        "flows_unreadable": None if reach.flows is not None else "nf_conntrack is not readable",
    }
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{reach.vantage}-{taken_at:%Y-%m-%d}.jsonl").open("a", encoding="utf-8") as record:
        record.write(json.dumps(line) + "\n")


def write_gitlab_outage(directory: Path, *, minutes: int = 4, now: dt.datetime | None = None) -> None:
    """IPv4 timeouts on gitlab.com:443 every minute, with the unrouted IPv6 line the probe writes beside each."""
    for minute in range(1, minutes + 1):
        ago = dt.timedelta(minutes=minute)
        write_reach(directory, Reach(outcome="timeout", ago=ago), now=now)
        write_reach(directory, Reach(family="ipv6", outcome="unrouted", errno=101, ago=ago), now=now)
