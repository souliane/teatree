"""Whether source code names the coordinating phase, however it is spelled, for the coordinator pins."""

import ast

from teatree.core.modelkit.phases import COORDINATING_PHASE


def names_the_coordinating_phase(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return value.value == COORDINATING_PHASE
    if isinstance(value, ast.Attribute):
        return value.attr == "COORDINATING_PHASE"
    return isinstance(value, ast.Name) and value.id == "COORDINATING_PHASE"


def filters_on_the_coordinating_phase(keyword: ast.keyword) -> bool:
    if keyword.arg == "phase":
        return names_the_coordinating_phase(keyword.value)
    if keyword.arg == "phase__in" and isinstance(keyword.value, ast.List | ast.Tuple | ast.Set):
        return any(names_the_coordinating_phase(element) for element in keyword.value.elts)
    return False
