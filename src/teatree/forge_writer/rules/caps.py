PER_ITEM_PER_HOUR_CEILING = 20
PER_DAY_CEILING = 300


def refusal(per_item_per_hour: int, per_day: int) -> str:
    if per_item_per_hour > PER_ITEM_PER_HOUR_CEILING or per_day > PER_DAY_CEILING:
        return (
            f"a cap of {per_item_per_hour} per item per hour and {per_day} per day is above the ceiling of "
            f"{PER_ITEM_PER_HOUR_CEILING} and {PER_DAY_CEILING}"
        )
    return ""
