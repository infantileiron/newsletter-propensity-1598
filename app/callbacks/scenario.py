"""题面固定场景的数据构造。

这里的数字不是测试断言的替代品；``tests/test_callback_cards.py`` 会直接使用
同一组边界数据验证持久化、并发和重启行为。
"""

from app.callbacks.domain import normalize_card, normalize_click

QUERY_DAY = 106

MARKET = "north"
NORTH_EDITION = "ED-A"
NORTH_TITLE = "北街通报"
NORTH_LOCATION = "north-street"
NORTH_COLUMN = (NORTH_EDITION, NORTH_TITLE, MARKET, NORTH_LOCATION)

STATION_EDITION = "ED-B"
STATION_TITLE = "北站调查信"
STATION_LOCATION = "north-station"
STATION_COLUMN = (STATION_EDITION, STATION_TITLE, MARKET, STATION_LOCATION)

ORIGINAL_TERM = 7
SIX_DAY_TERM = 6
FIVE_DAY_TERM = 5

OLD_BATCH = "seven-day-original"
NORTH_FIVE_BATCH = "north-street-five-day"
STATION_DUAL_BATCH = "north-station-dual-cards"

NORTH_READERS = 1200
OLD_DAY_100_COUNT = 600
OLD_DAY_101_COUNT = 600
NORTH_FIVE_COUNT = 20
INITIAL_CLICKED_COUNT = 10
LATE_CLICK_READER_INDEX = 11


def card(card_id, reader_id, edition_id, location, issued_day, term_days, batch):
    return normalize_card({
        "card_id": card_id,
        "reader_id": reader_id,
        "edition_id": edition_id,
        "market": MARKET,
        "location": location,
        "batch": batch,
        "issued_day": issued_day,
        "term_days": term_days,
    })


def old_seven_day_cards():
    """北街 1200 张原始七天卡：第 100/101 日各领 600 张。"""
    rows = []
    for index in range(1, OLD_DAY_100_COUNT + 1):
        rows.append(card(
            f"C-OLD-7-D100-{index:04d}", f"R-OLD-D100-{index:04d}",
            NORTH_EDITION, NORTH_LOCATION, 100, ORIGINAL_TERM, OLD_BATCH))
    for index in range(1, OLD_DAY_101_COUNT + 1):
        rows.append(card(
            f"C-OLD-7-D101-{index:04d}", f"R-OLD-D101-{index:04d}",
            NORTH_EDITION, NORTH_LOCATION, 101, ORIGINAL_TERM, OLD_BATCH))
    return rows


def north_five_day_cards():
    """北街另外 20 人，均在第 101 日领取五天卡。"""
    return [
        card(
            f"C-N5-{index:03d}", f"R-N5-{index:03d}",
            NORTH_EDITION, NORTH_LOCATION, 101, FIVE_DAY_TERM, NORTH_FIVE_BATCH)
        for index in range(1, NORTH_FIVE_COUNT + 1)
    ]


def initial_north_clicks():
    """原先已入账的 10 条点读记录，对应前 10 张五天卡。"""
    return [
        normalize_click({
            "record_id": f"CLK-N5-{index:03d}",
            "card_id": f"C-N5-{index:03d}",
            "click_day": 102,
        })
        for index in range(1, INITIAL_CLICKED_COUNT + 1)
    ]


LATE_NORTH_CLICK = normalize_click({
    "record_id": "CLK-N5-LATE-001",
    "card_id": f"C-N5-{LATE_CLICK_READER_INDEX:03d}",
    "click_day": 105,
})


def station_dual_cards():
    """北站同一读者的两张卡：第 100 日七天长卡，第 101 日五天短卡。"""
    return [
        card("C-STATION-LONG-7", "R-STATION-1", STATION_EDITION, STATION_LOCATION,
             100, ORIGINAL_TERM, STATION_DUAL_BATCH),
        card("C-STATION-SHORT-5", "R-STATION-1", STATION_EDITION, STATION_LOCATION,
             101, FIVE_DAY_TERM, STATION_DUAL_BATCH),
    ]


def station_clicks():
    return [
        normalize_click({"record_id": "CLK-STATION-LONG", "card_id": "C-STATION-LONG-7", "click_day": 102}),
        normalize_click({"record_id": "CLK-STATION-SHORT", "card_id": "C-STATION-SHORT-5", "click_day": 101}),
    ]


def north_query(include_roster=False):
    return {
        "edition_id": NORTH_EDITION,
        "market": MARKET,
        "location": NORTH_LOCATION,
        "day": QUERY_DAY,
        "include_roster": include_roster,
    }


def old_batch_query():
    return {**north_query(), "batch": OLD_BATCH}


def station_query(include_roster=True):
    return {
        "edition_id": STATION_EDITION,
        "market": MARKET,
        "location": STATION_LOCATION,
        "day": QUERY_DAY,
        "include_roster": include_roster,
    }


def station_appointment(card_id="C-STATION-SHORT-5"):
    return {
        "edition_id": STATION_EDITION,
        "reader_id": "R-STATION-1",
        "day": QUERY_DAY,
        "card_id": card_id,
    }


ALL_STORY_CARDS = [*old_seven_day_cards(), *north_five_day_cards(), *station_dual_cards()]
ALL_STORY_CLICKS = [*initial_north_clicks(), *station_clicks()]

TERM_POLICIES = [
    ("TERM-7-PRINTED", ORIGINAL_TERM, 1, "最初印在旧卡上的七天约定，已发卡快照不变"),
    ("TERM-6-NEW-PRINT", SIX_DAY_TERM, 2, "此后新卡第一次改为六天"),
    ("TERM-5-NEW-PRINT", FIVE_DAY_TERM, 3, "后来新卡改为五天"),
]
