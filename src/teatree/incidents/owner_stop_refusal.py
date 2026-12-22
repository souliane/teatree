from teatree.agents.result_schema_owner_stop import OWNER_STOP_SHAPE


def quotes_owner_stop_shape(error: str) -> bool:
    return OWNER_STOP_SHAPE in error
