"""试读卡片到期与订阅回访的纯函数口径。

这个模块不访问数据库，也不依赖 HTTP/CLI，方便用故事中的固定数据做单测和重放。

业务口径（与题面一一对应）：

* 卡片期限是发卡时的快照：``due_day = issued_day + term_days``。发行部之后把
  新卡改成六天、五天，不能用新期限重算已经发出的七天卡。
* 查询日 ``day >= due_day`` 时，这张卡已到可以来电回访的日期。
* 同一读者在同一专栏可能有多张卡；排班统计的最小名额单位是
  ``(edition_id, reader_id)``，不是卡片数，也不是点读记录数。
* 只要该读者在专栏下有任意一张卡到期，他就进入“可回访”桶，并选择当日最贴近
  到期的那张卡作为排班卡；其余未到期卡仍保留试读状态，但不另占名额。
* 点读记录只影响“点开过专栏”的人数，不改变到期/可回访人数；同一条记录重放
  也不能重复加人。
"""

from collections import defaultdict
from typing import Any, Iterable, Mapping

CALLBACK_DUE = "callback_due"
TRIALING = "trialing"

DAY_MIN = 0
DAY_MAX = 1_000_000
TERM_MIN = 1
TERM_MAX = 365
TEXT_MAX = 120


def text_value(value: Any, label: str, maximum: int = TEXT_MAX) -> str:
    """校验并规范化编号/名称类文本。"""
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} 须为 1–{maximum} 字的文本")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{label} 含有控制字符")
    return value.strip()


def optional_text(value: Any, label: str, maximum: int = TEXT_MAX) -> str | None:
    if value is None:
        return None
    return text_value(value, label, maximum)


def day_value(value: Any, label: str = "day") -> int:
    # bool 是 int 的子类，但 JSON 的 true/false 不能当作序日。
    if type(value) is not int or not DAY_MIN <= value <= DAY_MAX:
        raise ValueError(f"{label} 须为 {DAY_MIN} 至 {DAY_MAX} 的整数")
    return value


def _object(payload: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} 必须是对象")
    return payload


def normalize_query(payload: Any) -> dict[str, Any]:
    """规范化领班查询参数。

    除正式字段 ``edition_id`` 外，也接受故事/旧调用中可能使用的
    ``edition`` / ``column_id`` / ``column`` 别名；日期接受 ``query_day``。
    """
    body = _object(payload, "callback query")
    edition = body.get("edition_id", body.get("edition", body.get("column_id", body.get("column"))))
    edition_id = text_value(edition, "edition_id")
    day = day_value(body.get("day", body.get("query_day")), "day")
    market = optional_text(body.get("market"), "market")
    location = optional_text(body.get("location", body.get("area")), "location")
    batch = optional_text(body.get("batch"), "batch", 80)
    include_roster = body.get("include_roster", False)
    if type(include_roster) is not bool:
        raise ValueError("include_roster 必须是布尔值")
    return {
        "edition_id": edition_id,
        "day": day,
        "market": market,
        "location": location,
        "batch": batch,
        "include_roster": include_roster,
    }


def normalize_card(payload: Any) -> dict[str, Any]:
    """校验一张已发出的试读卡，并返回持久化用的普通 dict。"""
    body = _object(payload, "card")
    card_id = text_value(body.get("card_id"), "card_id", 120)
    reader_id = text_value(body.get("reader_id", body.get("reader")), "reader_id", 120)
    edition_id = text_value(body.get("edition_id", body.get("edition")), "edition_id")
    issued_day = day_value(body.get("issued_day", body.get("issue_day")), "issued_day")
    term_days = body.get("term_days", body.get("term"))
    if type(term_days) is not int or not TERM_MIN <= term_days <= TERM_MAX:
        raise ValueError(f"term_days 须为 {TERM_MIN} 至 {TERM_MAX} 的整数")
    return {
        "card_id": card_id,
        "reader_id": reader_id,
        "edition_id": edition_id,
        "market": optional_text(body.get("market"), "market", 80) or "",
        "location": optional_text(body.get("location", body.get("area")), "location", 80) or "",
        "batch": optional_text(body.get("batch"), "batch", 80) or "",
        "issued_day": issued_day,
        "term_days": term_days,
    }


def normalize_click(payload: Any) -> dict[str, Any]:
    """校验一条点读记录。记录到达时间不参与到期计算，只用于幂等入账。"""
    body = _object(payload, "click record")
    record_id = text_value(body.get("record_id", body.get("click_id")), "record_id", 120)
    card_id = text_value(body.get("card_id"), "card_id", 120)
    click_day = body.get("click_day")
    if click_day is not None:
        click_day = day_value(click_day, "click_day")
    return {"record_id": record_id, "card_id": card_id, "click_day": click_day}


def due_day(card: Mapping[str, Any]) -> int:
    """卡面上约定的可来电日期：领卡后的第 term_days 天。"""
    return int(card["issued_day"]) + int(card["term_days"])


def is_due(card: Mapping[str, Any], day: int) -> bool:
    return due_day(card) <= day


def _card_sort_key(card: Mapping[str, Any]) -> tuple[int, int, str]:
    return (due_day(card), int(card["issued_day"]), str(card["card_id"]))


def build_reader_roster(
    cards: Iterable[Mapping[str, Any]],
    clicks: Iterable[Mapping[str, Any]] = (),
    day: int = 0,
) -> list[dict[str, Any]]:
    """把卡片按读者-专栏聚合成排班名册，每个读者-专栏恰好一条。"""
    cards_by_card_id: dict[str, Mapping[str, Any]] = {}
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for card in cards:
        card_id = str(card["card_id"])
        cards_by_card_id[card_id] = card
        groups[(str(card["edition_id"]), str(card["reader_id"]))].append(card)

    clicks_by_card: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for click in clicks:
        clicks_by_card[str(click["card_id"])].append(click)

    roster: list[dict[str, Any]] = []
    for (edition_id, reader_id), reader_cards in sorted(groups.items()):
        due_cards = [card for card in reader_cards if is_due(card, day)]
        pending_cards = [card for card in reader_cards if not is_due(card, day)]

        if due_cards:
            # 同一天有多张到期卡时，优先排到期日最晚（最贴近本次查询日）的卡；
            # 题面北站读者因此选中第 106 日到期的五天短卡，而不是第 107 日才到期的长卡。
            scheduled_card = max(due_cards, key=_card_sort_key)
            status = CALLBACK_DUE
        else:
            scheduled_card = None
            status = TRIALING

        next_card = min(pending_cards, key=_card_sort_key, default=None)

        linked_clicks: list[Mapping[str, Any]] = []
        for card in reader_cards:
            linked_clicks.extend(clicks_by_card.get(str(card["card_id"]), ()))
        distinct_records = {str(click["record_id"]) for click in linked_clicks}

        locations = sorted({str(card.get("location") or "") for card in reader_cards if card.get("location")})
        markets = sorted({str(card.get("market") or "") for card in reader_cards if card.get("market")})
        roster.append({
            "edition_id": edition_id,
            "reader_id": reader_id,
            "status": status,
            "slot_count": 1,
            "card_count": len(reader_cards),
            "due_card_ids": [str(card["card_id"]) for card in sorted(due_cards, key=_card_sort_key)],
            "pending_card_ids": [str(card["card_id"]) for card in sorted(pending_cards, key=_card_sort_key)],
            "scheduled_card_id": str(scheduled_card["card_id"]) if scheduled_card is not None else None,
            "scheduled_due_day": due_day(scheduled_card) if scheduled_card is not None else None,
            "next_card_id": str(next_card["card_id"]) if next_card is not None else None,
            "next_due_day": due_day(next_card) if next_card is not None else None,
            "clicked": bool(distinct_records),
            "click_record_count": len(distinct_records),
            "markets": markets,
            "locations": locations,
        })
    return roster


def summarize_roster(roster: list[Mapping[str, Any]], query: Mapping[str, Any]) -> dict[str, Any]:
    callback_readers = [row for row in roster if row["status"] == CALLBACK_DUE]
    trialing_readers = [row for row in roster if row["status"] == TRIALING]
    return {
        "edition_id": query["edition_id"],
        "day": query["day"],
        "market": query.get("market"),
        "location": query.get("location"),
        "batch": query.get("batch"),
        "card_term_source": "printed_card_snapshot",
        "reader_count": len(roster),
        "card_count": sum(int(row["card_count"]) for row in roster),
        "due_card_count": sum(len(row["due_card_ids"]) for row in roster),
        # 排班名额按读者-专栏去重：多卡读者在这里只计一次。
        "callback_reader_count": len(callback_readers),
        "trialing_reader_count": len(trialing_readers),
        "clicked_callback_reader_count": sum(1 for row in callback_readers if row["clicked"]),
        "clicked_trialing_reader_count": sum(1 for row in trialing_readers if row["clicked"]),
        "clicked_reader_count": sum(1 for row in roster if row["clicked"]),
        "callback_reader_ids": [row["reader_id"] for row in callback_readers],
        "trialing_reader_ids": [row["reader_id"] for row in trialing_readers],
        "roster": roster if query.get("include_roster") else None,
    }


def filter_cards(cards: Iterable[Mapping[str, Any]], query: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    result = []
    for card in cards:
        if str(card["edition_id"]) != query["edition_id"]:
            continue
        if query.get("market") is not None and str(card.get("market") or "") != query["market"]:
            continue
        if query.get("location") is not None and str(card.get("location") or "") != query["location"]:
            continue
        if query.get("batch") is not None and str(card.get("batch") or "") != query["batch"]:
            continue
        result.append(card)
    return result


def query_cohort(
    cards: Iterable[Mapping[str, Any]],
    clicks: Iterable[Mapping[str, Any]] = (),
    payload: Any = None,
) -> dict[str, Any]:
    """完整查询：参数规范化、范围过滤、读者去重和汇总。

    默认走轻量聚合，避免为 1200 个单卡读者构造完整名册；只有
    ``include_roster=True`` 时才调用 :func:`build_reader_roster`。
    """
    query = normalize_query(payload if payload is not None else {})
    scoped_cards = filter_cards(list(cards), query)

    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    card_group: dict[str, tuple[str, str]] = {}
    for card in scoped_cards:
        key = (str(card["edition_id"]), str(card["reader_id"]))
        groups[key].append(card)
        card_group[str(card["card_id"])] = key

    clicked_keys: set[tuple[str, str]] = set()
    for click in clicks:
        key = card_group.get(str(click["card_id"]))
        if key is not None:
            clicked_keys.add(key)

    callback_reader_ids: list[str] = []
    trialing_reader_ids: list[str] = []
    due_card_count = 0
    clicked_callback_reader_count = 0
    clicked_trialing_reader_count = 0

    for (edition_id, reader_id), reader_cards in sorted(groups.items()):
        due_count = sum(1 for card in reader_cards if is_due(card, query["day"]))
        due_card_count += due_count
        clicked = (edition_id, reader_id) in clicked_keys
        if due_count:
            callback_reader_ids.append(reader_id)
            if clicked:
                clicked_callback_reader_count += 1
        else:
            trialing_reader_ids.append(reader_id)
            if clicked:
                clicked_trialing_reader_count += 1

    result = {
        "edition_id": query["edition_id"],
        "day": query["day"],
        "market": query.get("market"),
        "location": query.get("location"),
        "batch": query.get("batch"),
        "card_term_source": "printed_card_snapshot",
        "reader_count": len(groups),
        "card_count": len(scoped_cards),
        "due_card_count": due_card_count,
        # 排班名额按读者-专栏去重：多卡读者在这里只计一次。
        "callback_reader_count": len(callback_reader_ids),
        "trialing_reader_count": len(trialing_reader_ids),
        "clicked_callback_reader_count": clicked_callback_reader_count,
        "clicked_trialing_reader_count": clicked_trialing_reader_count,
        "clicked_reader_count": clicked_callback_reader_count + clicked_trialing_reader_count,
        "callback_reader_ids": callback_reader_ids,
        "trialing_reader_ids": trialing_reader_ids,
        "roster": None,
    }
    if query.get("include_roster"):
        result["roster"] = build_reader_roster(scoped_cards, clicks, query["day"])
    return result


def current_term_audit(
    cards: Iterable[Mapping[str, Any]],
    day: int,
    terms: Iterable[int] = (7, 6, 5),
) -> dict[str, Any]:
    """复现“用当前新期限重算旧卡”的错误口径，仅用于回归对比。

    题面中同一批 1200 张七天旧卡，在第 106 日分别被错误套上 7/6/5 天
    期限时，会得到 0/600/1200；正确实现必须始终使用每张卡自己的
    ``term_days``，因此正式查询不会发生这种漂移。
    """
    source_cards = list(cards)
    rows = []
    for term in terms:
        if type(term) is not int or not TERM_MIN <= term <= TERM_MAX:
            raise ValueError("audit term 须为有效整数")
        projected = [{**card, "term_days": term} for card in source_cards]
        roster = build_reader_roster(projected, (), day)
        summary = summarize_roster(roster, {"edition_id": source_cards[0]["edition_id"] if source_cards else "",
                                            "day": day})
        rows.append({
            "term_days": term,
            "callback_reader_count": summary["callback_reader_count"],
            "due_card_count": summary["due_card_count"],
            "trialing_reader_count": summary["trialing_reader_count"],
        })
    return {"day": day, "terms": list(terms), "misapplied_policy_results": rows}
