"""Teatree's glue between its dashboard data and the ac-ui tags."""

from ac_ui.components import tone_of
from django import template

from teatree.dash.loop_matrix import LoopMatrix
from teatree.dash.loop_matrix_rows import MatrixRows, matrix_rows
from teatree.dash.selectors import group_hue

register = template.Library()
register.filter("group_hue", group_hue)
register.filter("tone", tone_of)


@register.simple_tag(takes_context=True)
def preset_matrix_rows(context: template.Context, matrix: LoopMatrix) -> MatrixRows:
    return matrix_rows(matrix, str(context.get("csrf_token", "")))
