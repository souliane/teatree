"""The preset matrix as ac-ui table rows: one row per loop or colleague action, one toggle per preset."""

from dataclasses import dataclass

from ac_ui import render
from django.urls import reverse
from django.utils.safestring import SafeString

from teatree.core.colleague_actions import ALL_ACTIONS
from teatree.dash.loop_matrix import ActionCell, ActionMatrixRow, LoopCell, LoopMatrix, LoopMatrixRow
from teatree.loops.plain_words import loop_sentence, loop_title

type CellValue = str | SafeString | list[SafeString] | None
type TableRow = dict[str, str | list[CellValue]]

_SWAP = {"hx_target": "#presets-body", "hx_swap": "morph:innerHTML"}
_OWNER_VOICE = "every action, and posts in the owner's name"


@dataclass(frozen=True, slots=True)
class MatrixRows:
    loops: list[TableRow]
    actions: list[TableRow]


@dataclass(frozen=True, slots=True)
class _Posts:
    entry: str
    action: str
    loops: str
    csrf_token: str

    def toggle(self, label: str, *, on: bool, url: str, **fields: str | bool) -> SafeString:
        return render(
            "button",
            label,
            kind="primary" if on else "default",
            size="sm",
            post=url,
            csrf_token=self.csrf_token,
            **fields,
            **_SWAP,
        )


def matrix_rows(matrix: LoopMatrix, csrf_token: str) -> MatrixRows:
    posts = _Posts(reverse("dash:preset_entry"), reverse("dash:preset_action"), reverse("dash:loops"), csrf_token)
    owner_voice = {
        "key": "action-all",
        "cells": [
            _described([render("phrase", ALL_ACTIONS, code=True)], _OWNER_VOICE),
            None,
            *(_action_toggle(posts, ALL_ACTIONS, cell) for cell in matrix.owner_voice),
        ],
    }
    return MatrixRows(
        loops=[_loop_row(posts, row) for row in matrix.loops],
        actions=[owner_voice, *(_action_row(posts, row) for row in matrix.actions)],
    )


def _loop_row(posts: _Posts, row: LoopMatrixRow) -> TableRow:
    link = render("link", loop_title(row.loop), f"{posts.loops}#loop-{row.loop}")
    name = [
        *_described([link], loop_sentence(row.loop, row.description)),
        *(render("badge", label) for label in row.labels),
    ]
    return {
        "key": f"loop-{row.loop}",
        "cells": [name, row.period, row.uses_tokens, *(_loop_toggle(posts, row.loop, cell) for cell in row.cells)],
    }


def _loop_toggle(posts: _Posts, loop: str, cell: LoopCell) -> CellValue:
    state = "on" if cell.on else "off"
    button = posts.toggle(
        state,
        on=cell.on,
        url=posts.entry,
        pressed=cell.on,
        hidden_preset=cell.preset,
        hidden_loop=loop,
        hidden_state=cell.toggle_to,
        data_preset=cell.preset,
        data_loop=loop,
        aria_label=f"{loop} in {cell.preset}: {state}",
    )
    return _marked(button, differs=cell.differs)


def _action_row(posts: _Posts, row: ActionMatrixRow) -> TableRow:
    action = _described([render("phrase", row.name, code=True)], row.description)
    loop = [render("phrase", row.loop, code=True), *(render("badge", label) for label in row.loop_labels)]
    return {
        "key": f"action-{row.name}",
        "cells": [action, loop, *(_action_toggle(posts, row.name, cell) for cell in row.cells)],
    }


def _action_toggle(posts: _Posts, action: str, cell: ActionCell) -> CellValue:
    button = posts.toggle(
        _action_label(action, cell),
        on=cell.allowed,
        url=posts.action,
        hidden_preset=cell.preset,
        hidden_action=action,
        hidden_verb=cell.toggle_to,
        data_preset=cell.preset,
        data_action=action,
    )
    return _marked(button, differs=cell.differs)


def _action_label(action: str, cell: ActionCell) -> str:
    if action == ALL_ACTIONS:
        return "allow all" if cell.allowed else "hold"
    if not cell.allowed:
        return "hold"
    return "allow (via *)" if cell.via_all else "allow"


def _described(head: list[SafeString], description: str) -> list[SafeString]:
    return [*head, render("phrase", description, muted=True)] if description else head


def _marked(button: SafeString, *, differs: bool) -> CellValue:
    return [button, render("badge", "≠ shipped", "danger")] if differs else button


__all__ = ["MatrixRows", "matrix_rows"]
