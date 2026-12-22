"""Read the rows of a Notion database or data source: the one query ``t3 notion query`` and ``notion_query`` share.

A ``collection://<id>`` reference is a data source by its own spelling, so a caller holding one cannot ask
the database endpoint for it by mistake. A failed read raises; an empty list means the table holds no row.
"""

from typing import cast

from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import normalize_object_id
from teatree.backends.notion.properties import plain_property_value
from teatree.types import RawAPIDict

DATA_SOURCE_SCHEME = "collection://"
_ROW_FIELDS = ("id", "url", "created_time", "last_edited_time", "archived", "in_trash")


class RowQuery:
    def __init__(self, client: NotionClient) -> None:
        self._client = client

    def run(
        self,
        source: str,
        *,
        data_source: bool = False,
        db_filter: RawAPIDict | None = None,
        limit: int = 0,
        plain: bool = False,
    ) -> RawAPIDict:
        target = normalize_object_id(source)
        window = self._client.query_rows(
            target,
            data_source=data_source or source.strip().startswith(DATA_SOURCE_SCHEME),
            db_filter=db_filter,
            max_rows=limit,
        )
        return {
            "count": len(window.rows),
            "complete": window.complete,
            "rows": [self.plain(row) for row in window.rows] if plain else window.rows,
        }

    @staticmethod
    def plain(row: RawAPIDict) -> RawAPIDict:
        properties = row.get("properties")
        carried = cast("RawAPIDict", properties) if isinstance(properties, dict) else {}
        return {
            **{field: row[field] for field in _ROW_FIELDS if field in row},
            "properties": {name: plain_property_value(cast("RawAPIDict", prop)) for name, prop in carried.items()},
        }
