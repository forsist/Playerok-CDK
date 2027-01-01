"""Подробности лота владельца. В списке товаров возвращается сокращённый ItemProfile."""

import logging

log = logging.getLogger(__name__)

# Операция item из playerokapi/_queries.py. Данные выдачи (dataFields) в карточку не попадают.
ITEM_HASH = "1cdb4b335f6c119db77883451f41cef83fc449f79f021627f27b76ec49203487"
ITEM_QUERY = """
query item($id: UUID, $slug: String) {
  item(id: $id, slug: $slug) {
    __typename id slug name description price rawPrice status comment
    quantity { stock }
    category { name }
    game { name }
    user { id username rating testimonialCounter }
    ... on MyItem {
      priority viewsCounter dealsCounter createdAt updatedAt
      republishAvailable mayBePublished keepInSale
    }
  }
}
"""


async def _fetch_item(api, item_id=None, *, slug=None):
    return await api._read_query(
        "item", ITEM_HASH, ITEM_QUERY,
        {"id": item_id, "slug": slug, "hasSupportAccess": False, "showForbiddenImage": True},
        "/products/[slug]",
    )


async def get_lot_details(api, item: dict) -> dict:
    """Запрашиваем только открытый лот, не изменяя кэш списка."""
    fields = ("id", "slug", "name", "price", "status", "description", "comment", "game",
              "category", "priority", "createdAt", "updatedAt", "viewsCounter",
              "dealsCounter", "viewsCount", "salesCount", "user")
    result = {key: item[key] for key in fields if key in item}
    # При принудительном обновлении API уже возвращает полную карточку MyItem.
    if item.get("__typename") != "MyItem":
        try:
            payload = await _fetch_item(api, item["id"])
        except (OSError, RuntimeError, ValueError) as exc:
            log.info("Карточка товара из списка (%s)", type(exc).__name__)
            payload = None
        detail = payload.get("item") if isinstance(payload, dict) else None
        owner_id = (item.get("user") or {}).get("id")
        if (isinstance(detail, dict) and detail.get("id") == item["id"]
                and detail.get("__typename", "MyItem") == "MyItem"
                and (not owner_id or (detail.get("user") or {}).get("id", owner_id) == owner_id)):
            for key in fields:
                if key not in detail:
                    continue
                if key == "user" and isinstance(detail[key], dict):
                    seller = {k: v for k, v in detail[key].items() if v is not None}
                    result[key] = {**(result.get(key) or {}), **seller}
                elif detail[key] is not None or key in ("description", "comment"):
                    result[key] = detail[key]
        else:
            result["_details_unavailable"] = True
    for source, target in (("dealsCounter", "salesCount"), ("viewsCounter", "viewsCount")):
        if result.get(source) is not None:
            result[target] = result[source]
    return result
