"""试读卡片、点读记录和回访排班的 SQLite 持久化。

所有写操作都由 ``CatalogService`` 包在一个写事务中；WAL 模式下查询使用独立
只读事务，因此点读记录入账期间仍能查到一致的人数快照。

幂等有两层保障：

1. ``callback_click_records.record_id`` 主键保证同一条点读记录只落一次；
2. Service 层可选的 ``Idempotency-Key``/``journal.requests`` 保证同一 HTTP
   重试键读回同一响应。

服务重启后数据来自 SQLite 文件，汇总查询始终从卡片快照和点读表重算，不依赖
进程内计数。
"""

from uuid import uuid4
from typing import Any, Mapping

from app.callbacks import domain, scenario
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import integer


def install(connection) -> None:
    """创建回调域表和索引；对已存在的库可重复执行。"""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_columns (
            edition_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            market TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_term_policies (
            policy_id TEXT PRIMARY KEY,
            term_days INTEGER NOT NULL CHECK(term_days BETWEEN 1 AND 365),
            introduced_order INTEGER NOT NULL UNIQUE,
            note TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_cards (
            card_id TEXT PRIMARY KEY,
            edition_id TEXT NOT NULL,
            reader_id TEXT NOT NULL,
            market TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            batch TEXT NOT NULL DEFAULT '',
            issued_day INTEGER NOT NULL CHECK(issued_day BETWEEN 0 AND 1000000),
            term_days INTEGER NOT NULL CHECK(term_days BETWEEN 1 AND 365),
            actor TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_click_records (
            record_id TEXT PRIMARY KEY,
            card_id TEXT NOT NULL REFERENCES callback_cards(card_id),
            edition_id TEXT NOT NULL,
            reader_id TEXT NOT NULL,
            market TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            click_day INTEGER CHECK(click_day IS NULL OR click_day BETWEEN 0 AND 1000000),
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_appointments (
            appointment_id TEXT PRIMARY KEY,
            edition_id TEXT NOT NULL,
            reader_id TEXT NOT NULL,
            day INTEGER NOT NULL CHECK(day BETWEEN 0 AND 1000000),
            card_id TEXT NOT NULL REFERENCES callback_cards(card_id),
            status TEXT NOT NULL DEFAULT 'scheduled'
                CHECK(status IN ('scheduled', 'completed', 'canceled')),
            actor TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (edition_id, reader_id, day)
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_cards_scope "
        "ON callback_cards(edition_id, market, location, batch)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_cards_reader "
        "ON callback_cards(edition_id, reader_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_cards_due "
        "ON callback_cards(issued_day, term_days)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_clicks_card "
        "ON callback_click_records(card_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_clicks_reader "
        "ON callback_click_records(edition_id, reader_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS callback_appointments_day "
        "ON callback_appointments(edition_id, day)"
    )


def _business_error(error: ValueError) -> BusinessError:
    return BusinessError(str(error)[:300])


def _normalize_query(payload: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return domain.normalize_query(payload)
    except ValueError as error:
        raise _business_error(error) from error


def _resolve_edition(db, query: dict[str, Any]) -> dict[str, Any]:
    """允许用专栏标题查询；正式存储仍以 edition_id 为分区键。"""
    value = query["edition_id"]
    row = db.execute(
        "SELECT edition_id FROM callback_columns WHERE edition_id=? OR title=?",
        (value, value),
    ).fetchone()
    if row is not None:
        query["edition_id"] = row["edition_id"]
    return query


def _fetch_cards(db, query: Mapping[str, Any]) -> list[dict[str, Any]]:
    sql = "SELECT * FROM callback_cards WHERE edition_id=?"
    params: list[Any] = [query["edition_id"]]
    for field, column in (("market", "market"), ("location", "location"), ("batch", "batch")):
        if query.get(field) is not None:
            sql += f" AND {column}=?"
            params.append(query[field])
    sql += " ORDER BY issued_day, term_days, card_id"
    return [dict(row) for row in db.execute(sql, params).fetchall()]


def _fetch_clicks(db, edition_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(
        "SELECT * FROM callback_click_records WHERE edition_id=? ORDER BY record_id",
        (edition_id,),
    ).fetchall()]


def _scope_sql_and_params(query: Mapping[str, Any]) -> tuple[str, list[Any]]:
    where = ["edition_id=?"]
    params: list[Any] = [query["edition_id"]]
    for field, column in (("market", "market"), ("location", "location"), ("batch", "batch")):
        if query.get(field) is not None:
            where.append(f"{column}=?")
            params.append(query[field])
    return " AND ".join(where), params


def _sql_summary(db, query: Mapping[str, Any]) -> dict[str, Any]:
    """用索引聚合直接得到读者-专栏级计数；默认查询不走 Python 全量名册。"""
    scope_where, scope_params = _scope_sql_and_params(query)
    sql = f"""
        WITH scoped_cards AS (
            SELECT card_id, edition_id, reader_id, issued_day, term_days
            FROM callback_cards
            WHERE {scope_where}
        ),
        reader_groups AS (
            SELECT edition_id, reader_id,
                   COUNT(*) AS card_count,
                   SUM(CASE WHEN issued_day + term_days <= ? THEN 1 ELSE 0 END) AS due_card_count
            FROM scoped_cards
            GROUP BY edition_id, reader_id
        ),
        clicked_groups AS (
            SELECT c.edition_id, c.reader_id, COUNT(DISTINCT k.record_id) AS click_count
            FROM callback_click_records k
            JOIN scoped_cards c ON c.card_id = k.card_id
            GROUP BY c.edition_id, c.reader_id
        )
        SELECT g.reader_id AS reader_id,
               g.card_count AS card_count,
               g.due_card_count AS due_card_count,
               COALESCE(k.click_count, 0) AS click_count
        FROM reader_groups g
        LEFT JOIN clicked_groups k
          ON k.edition_id = g.edition_id AND k.reader_id = g.reader_id
        ORDER BY g.reader_id
    """
    rows = db.execute(sql, [*scope_params, query["day"]]).fetchall()

    callback_reader_ids: list[str] = []
    trialing_reader_ids: list[str] = []
    card_count = 0
    due_card_count = 0
    clicked_callback = 0
    clicked_trialing = 0
    clicked_total = 0
    for row in rows:
        reader_id = row["reader_id"]
        card_count += int(row["card_count"])
        due_count = int(row["due_card_count"])
        due_card_count += due_count
        clicked = int(row["click_count"]) > 0
        if clicked:
            clicked_total += 1
        if due_count > 0:
            callback_reader_ids.append(reader_id)
            if clicked:
                clicked_callback += 1
        else:
            trialing_reader_ids.append(reader_id)
            if clicked:
                clicked_trialing += 1

    return {
        "edition_id": query["edition_id"],
        "day": query["day"],
        "market": query.get("market"),
        "location": query.get("location"),
        "batch": query.get("batch"),
        "card_term_source": "printed_card_snapshot",
        "reader_count": len(rows),
        "card_count": card_count,
        "due_card_count": due_card_count,
        "callback_reader_count": len(callback_reader_ids),
        "trialing_reader_count": len(trialing_reader_ids),
        "clicked_callback_reader_count": clicked_callback,
        "clicked_trialing_reader_count": clicked_trialing,
        "clicked_reader_count": clicked_total,
        "callback_reader_ids": callback_reader_ids,
        "trialing_reader_ids": trialing_reader_ids,
        "roster": None,
    }


def query_summary(db, payload: Mapping[str, Any]) -> dict[str, Any]:
    query = _resolve_edition(db, _normalize_query(payload))
    if query.get("include_roster"):
        cards = _fetch_cards(db, query)
        clicks = _fetch_clicks(db, query["edition_id"])
        try:
            return domain.query_cohort(cards, clicks, query)
        except ValueError as error:
            raise _business_error(error) from error
    return _sql_summary(db, query)



def query_roster(db, payload: Mapping[str, Any]) -> dict[str, Any]:
    body = dict(payload) if isinstance(payload, Mapping) else {}
    body["include_roster"] = True
    return query_summary(db, body)


def term_audit(db, payload: Mapping[str, Any]) -> dict[str, Any]:
    query = _resolve_edition(db, _normalize_query(payload))
    cards = _fetch_cards(db, query)
    raw_terms = payload.get("terms") if isinstance(payload, Mapping) else None
    if raw_terms is None:
        rows = db.execute(
            "SELECT term_days FROM callback_term_policies ORDER BY introduced_order"
        ).fetchall()
        terms = [int(row["term_days"]) for row in rows] or [7, 6, 5]
    else:
        if not isinstance(raw_terms, list) or not 1 <= len(raw_terms) <= 10:
            raise BusinessError("terms 须为 1–10 个期限整数的数组")
        terms = raw_terms
    try:
        return domain.current_term_audit(cards, query["day"], terms)
    except ValueError as error:
        raise _business_error(error) from error


def import_cards(db, payload: Mapping[str, Any], actor: str = "") -> dict[str, Any]:
    """批量导入已发出的卡；同一 card_id 的相同内容为重放，不同内容拒绝改写。"""
    if not isinstance(payload, Mapping):
        raise BusinessError("card import payload must be an object")
    raw_cards = payload.get("cards")
    if not isinstance(raw_cards, list) or not 1 <= len(raw_cards) <= 5000:
        raise BusinessError("cards 须为 1–5000 条的数组")

    results = []
    inserted = 0
    replayed = 0
    for raw_card in raw_cards:
        try:
            card = domain.normalize_card(raw_card)
        except ValueError as error:
            raise _business_error(error) from error

        existing = db.execute(
            "SELECT card_id,edition_id,reader_id,market,location,batch,issued_day,term_days "
            "FROM callback_cards WHERE card_id=?",
            (card["card_id"],),
        ).fetchone()
        identity = {key: card[key] for key in (
            "card_id", "edition_id", "reader_id", "market", "location", "batch",
            "issued_day", "term_days",
        )}
        if existing is not None:
            same = all(existing[key] == card[key] for key in identity)
            if not same:
                raise Conflict(
                    "已发出卡片的印刷约定不可改写",
                    details={"card_id": card["card_id"]},
                )
            results.append({**identity, "recorded": False, "changed": False})
            replayed += 1
            continue

        db.execute(
            "INSERT INTO callback_cards("
            "card_id,edition_id,reader_id,market,location,batch,issued_day,term_days,actor"
            ") VALUES (?,?,?,?,?,?,?,?,?)",
            (card["card_id"], card["edition_id"], card["reader_id"], card["market"],
             card["location"], card["batch"], card["issued_day"], card["term_days"], actor),
        )
        results.append({**identity, "recorded": True, "changed": True})
        inserted += 1

    return {"results": results, "inserted": inserted, "replayed": replayed}


def record_click(db, payload: Mapping[str, Any], actor: str = "") -> dict[str, Any]:
    """入账一条点读记录；record_id 主键保证重试不重复加人。"""
    try:
        click = domain.normalize_click(payload)
    except ValueError as error:
        raise _business_error(error) from error

    card = db.execute(
        "SELECT * FROM callback_cards WHERE card_id=?", (click["card_id"],)
    ).fetchone()
    if card is None:
        raise Missing("点读记录对应的试读卡不存在", details={"card_id": click["card_id"]})

    existing = db.execute(
        "SELECT record_id,card_id,click_day FROM callback_click_records WHERE record_id=?",
        (click["record_id"],),
    ).fetchone()
    if existing is not None:
        if existing["card_id"] != click["card_id"] or (
            click["click_day"] is not None and existing["click_day"] is not None
            and existing["click_day"] != click["click_day"]
        ):
            raise Conflict(
                "同一点读记录号已用于不同内容",
                details={"record_id": click["record_id"]},
            )
        return {
            "record_id": click["record_id"],
            "card_id": click["card_id"],
            "edition_id": card["edition_id"],
            "reader_id": card["reader_id"],
            "recorded": False,
            "replayed": True,
        }

    db.execute(
        "INSERT INTO callback_click_records("
        "record_id,card_id,edition_id,reader_id,market,location,click_day"
        ") VALUES (?,?,?,?,?,?,?)",
        (click["record_id"], click["card_id"], card["edition_id"], card["reader_id"],
         card["market"], card["location"], click["click_day"]),
    )
    return {
        "record_id": click["record_id"],
        "card_id": click["card_id"],
        "edition_id": card["edition_id"],
        "reader_id": card["reader_id"],
        "recorded": True,
        "replayed": False,
        "actor": actor,
    }


def schedule_appointment(db, payload: Mapping[str, Any], actor: str = "") -> dict[str, Any]:
    """按查询日名册为一个读者-专栏安排唯一回访名额。"""
    if not isinstance(payload, Mapping):
        raise BusinessError("appointment payload must be an object")
    try:
        edition_id = domain.text_value(payload.get("edition_id", payload.get("edition")), "edition_id")
        reader_id = domain.text_value(payload.get("reader_id"), "reader_id")
        day = domain.day_value(payload.get("day", payload.get("query_day")), "day")
        requested_card = payload.get("card_id")
        if requested_card is not None:
            requested_card = domain.text_value(requested_card, "card_id", 120)
    except ValueError as error:
        raise _business_error(error) from error

    cards = [dict(row) for row in db.execute(
        "SELECT * FROM callback_cards WHERE edition_id=? AND reader_id=? ORDER BY card_id",
        (edition_id, reader_id),
    ).fetchall()]
    if not cards:
        raise Missing("该读者在该专栏下没有试读卡")
    clicks = _fetch_clicks(db, edition_id)
    roster = domain.build_reader_roster(cards, clicks, day)
    entry = next((row for row in roster if row["reader_id"] == reader_id), None)
    if entry is None:  # pragma: no cover - grouping always creates the entry
        raise Missing("读者名册不存在")
    if entry["status"] != domain.CALLBACK_DUE:
        raise BusinessError("该读者在查询日仍有未到期卡，只能占试读名额，不能安排可回访电话")

    card_id = requested_card or entry["scheduled_card_id"]
    if card_id not in entry["due_card_ids"]:
        raise BusinessError("排班卡必须是查询日已经到期的卡；未到期长卡不能作为本次回访卡")

    existing = db.execute(
        "SELECT * FROM callback_appointments WHERE edition_id=? AND reader_id=? AND day=?",
        (edition_id, reader_id, day),
    ).fetchone()
    if existing is not None:
        if existing["card_id"] != card_id:
            raise Conflict("同一读者同一专栏同一天只能占一个回访名额")
        return {**dict(existing), "created": False, "roster_status": entry["status"]}

    appointment_id = f"APPT-{uuid4().hex}"
    db.execute(
        "INSERT INTO callback_appointments("
        "appointment_id,edition_id,reader_id,day,card_id,status,actor"
        ") VALUES (?,?,?,?,?,?,?)",
        (appointment_id, edition_id, reader_id, day, card_id, "scheduled", actor),
    )
    row = db.execute(
        "SELECT * FROM callback_appointments WHERE appointment_id=?", (appointment_id,)
    ).fetchone()
    return {**dict(row), "created": True, "roster_status": entry["status"]}


def list_appointments(db, edition_id: str, day: int | None = None) -> dict[str, Any]:
    edition_id = domain.text_value(edition_id, "edition_id")
    params: list[Any] = [edition_id]
    sql = "SELECT * FROM callback_appointments WHERE edition_id=?"
    if day is not None:
        day = integer(day, "day", 0)
        sql += " AND day=?"
        params.append(day)
    sql += " ORDER BY day, reader_id, appointment_id"
    return {"edition_id": edition_id, "appointments": [dict(row) for row in db.execute(sql, params)]}


def seed_story(db) -> dict[str, Any]:
    """幂等写入题面固定场景：1222 张卡、12 条初始点读和三版卡期限历史。"""
    for column in (scenario.NORTH_COLUMN, scenario.STATION_COLUMN):
        edition_id, title, market, location = column
        db.execute(
            "INSERT OR IGNORE INTO callback_columns(edition_id,title,market,location) "
            "VALUES (?,?,?,?)",
            (edition_id, title, market, location),
        )
    for policy_id, term_days, order, note in scenario.TERM_POLICIES:
        db.execute(
            "INSERT OR IGNORE INTO callback_term_policies(policy_id,term_days,introduced_order,note) "
            "VALUES (?,?,?,?)",
            (policy_id, term_days, order, note),
        )

    cards_result = import_cards(db, {"cards": scenario.ALL_STORY_CARDS}, "story-seed")
    initial_clicks = [*scenario.ALL_STORY_CLICKS]
    click_results = [record_click(db, click, "story-seed") for click in initial_clicks]
    return {
        "columns": [scenario.NORTH_EDITION, scenario.STATION_EDITION],
        "cards_total": len(scenario.ALL_STORY_CARDS),
        "cards_inserted": cards_result["inserted"],
        "cards_replayed": cards_result["replayed"],
        "initial_click_records": len(initial_clicks),
        "clicks_inserted": sum(1 for item in click_results if item["recorded"]),
        "clicks_replayed": sum(1 for item in click_results if not item["recorded"]),
        "late_click": scenario.LATE_NORTH_CLICK,
    }
