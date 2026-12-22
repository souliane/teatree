from typing import TypedDict


class HeadlessAdmissionJson(TypedDict):
    ceiling: int
    bound: int
    occupied: int
    work_occupied: int
    loop_occupied: int
    loop_places: int
    coordinator_occupied: int
    coordinator_places: int
    reason: str
    inputs: dict[str, dict[str, float | str | None]]
    token_pressure: float
    token_reason: str
    rank: str
    reserved_seats: int
    holding: str


def admission_line(status: HeadlessAdmissionJson) -> str:
    inputs = "; ".join(
        f"{name}={metric['value']} source={metric['source']} scope={metric['scope']} "
        f"age={metric['age']}s danger={metric['danger']}"
        for name, metric in status["inputs"].items()
    )
    return (
        f"agent admission: measured count {status['ceiling']} bound {status['bound']} "
        f"occupied {status['occupied']}; {status['reason']}; rank {status['rank']}; "
        f"ticket and review places {status['work_occupied']} occupied, "
        f"loop places {status['loop_occupied']}/{status['loop_places']} occupied, "
        f"coordinator {status['coordinator_occupied']}/{status['coordinator_places']} occupied; "
        f"reserved expedited seats {status['reserved_seats']}; holding {status['holding'] or 'none'}; "
        f"token pressure {status['token_pressure']:.2f} {status['token_reason']}; {inputs}"
    )
