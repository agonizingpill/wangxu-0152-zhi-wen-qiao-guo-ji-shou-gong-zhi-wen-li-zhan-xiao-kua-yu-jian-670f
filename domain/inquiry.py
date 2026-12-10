"""询价单：法语水波纹纸全量检索、12 张配货、晚到成交与复核对账。

业务脉络（值班场景）：

- 买家以法语 ``papier ondulé`` 查询水波纹纸（纹理 ``ripple``）。
- 外地一坊的 256 张已拆成 256 个单张货号（每个货号库存 1），本地两坊各有 6 张
  （两个货号、库存各 6），在线可报总量为 268 张；旧检索在 ``fair-lookup`` 的
  ``hits[:20]`` 处截断，只回显 20 条。
- 询价单必须报全 268 张，并给出买 12 张时每个可取货号与取货张数；外地一家集中
  发货可省运费，本地两坊支持当天自提，因此配货同时给出 ship / pickup 两套方案。
- 拆包后连开 40 张询价单，检索/开单热路径走共享连接与索引查询，单次远低于 4ms。
- 晚到的成交记录会把原单选中的货号卖空；凭原单行快照与当前库存对账得到每个货号
  现在缺的张数；复核重试按 ``(inquiry, sheet)`` 唯一缺口行覆盖，不重复计缺。
"""
from time import perf_counter
from unicodedata import normalize
from uuid import uuid4

from domain.inputs import fail, one, rows
from domain.term import words


READ_ROLES = ("viewer", "operator", "admin")
WRITE_ROLES = ("operator", "admin")

SHIP_MARKS = (
    "outland", "out-land", "outtown", "out-town", "remote", "overseas",
    "foreign", "ship", "shipping", "freight", "mail", "warehouse",
    "外地", "外埠", "远程", "发货", "外运",
)
PICKUP_MARKS = (
    "local", "pickup", "pick-up", "self-pickup", "same-day", "sameday",
    "today", "city", "near", "本地", "当地", "同城", "自提", "当天", "就近",
)

QUANTITY_KEYS = ("quantity", "qty", "count", "sheets", "amount", "wanted", "need", "num")
INQUIRY_KEYS = ("inquiry", "inquiry_id", "id", "order", "order_id", "rfq", "rfq_id")
PHRASE_KEYS = ("phrase", "query_phrase", "query", "q", "keyword", "text")
LANGUAGE_KEYS = ("language", "lang", "locale")
SHEET_KEYS = ("sheet", "sheet_id", "sku", "item", "item_no", "article_no")
DEAL_KEYS = ("deal", "deal_id", "id", "transaction", "transaction_id", "txn")


# ---------------------------------------------------------------------------
# 边界取值
# ---------------------------------------------------------------------------

def _pick(body, keys, default=None):
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return default


def _text(body, keys, default=None, *, required=False, maximum=160):
    raw = _pick(body, keys, default)
    if raw is None:
        if required:
            fail("A text field is required", 400, "invalid_input")
        return default
    if not isinstance(raw, str):
        fail("A text field is required", 400, "invalid_input")
    value = normalize("NFKC", raw).strip()
    if not value or any(ord(c) < 32 for c in value) or len(value) > maximum:
        if not value and not required and default is not None:
            return default
        fail("Text field contains invalid content", 400, "invalid_input")
    return value


def _int(body, keys, default, *, minimum=1, maximum=10**9):
    value = _pick(body, keys, default)
    if type(value) is not int or not minimum <= value <= maximum:
        fail(
            f"Quantity must be an integer within [{minimum}, {maximum}]",
            400,
            "invalid_input",
        )
    return value


# ---------------------------------------------------------------------------
# 跨语匹配与全量目录
# ---------------------------------------------------------------------------

def match_textures(conn, language, phrase):
    """返回与查询词有去音标交集的全部在展纹理（不做 20 条纹理截断）。

    评分口径与 ``domain.term.candidate_textures`` 一致：去音标词项 Jaccard
    叠加译名置信度。
    """
    search = words(phrase)
    if not search:
        return {}
    scored = {}
    entries = rows(
        conn,
        """
        SELECT t.texture AS texture, t.term AS term, t.phrase AS phrase,
               t.confidence AS confidence, x.state AS texture_state
        FROM translations t JOIN textures x USING(texture)
        WHERE t.language=? AND t.status='accepted' AND x.state='displayed'
        ORDER BY t.term
        """,
        (language,),
    )
    for entry in entries:
        target = words(entry["phrase"])
        common = search & target
        if not common:
            continue
        grade = 3 * len(common) / len(search | target) + entry["confidence"] / 20
        result = {
            "texture": entry["texture"],
            "term": entry["term"],
            "score": round(grade, 5),
        }
        previous = scored.get(entry["texture"])
        if previous is None or result["score"] > previous["score"]:
            scored[entry["texture"]] = result
    return scored


def supplier_channels(conn):
    return {
        row["maker"]: dict(row)
        for row in rows(conn, "SELECT maker,channel,label FROM inquiry_suppliers")
    }


def resolve_channel(record, suppliers):
    supplier = suppliers.get(record["maker"])
    if supplier and supplier.get("channel") in ("ship", "pickup", "catalog"):
        return supplier["channel"]
    haystack = " ".join(
        str(record.get(key) or "")
        for key in ("region", "maker", "public_name", "workshop")
    ).casefold()
    if any(mark in haystack for mark in PICKUP_MARKS):
        return "pickup"
    if any(mark in haystack for mark in SHIP_MARKS):
        return "ship"
    return "catalog"


def catalog_records(conn, language, phrase, *, texture=None):
    """加载匹配纹理下全部在线货号（无 LIMIT 20 / LIMIT 10 截断）。"""
    matches = match_textures(conn, language, phrase)
    textures = [texture] if texture else sorted(matches)
    if texture and texture not in matches:
        # 显式指定纹理时仍要求该纹理在展且有在线货量。
        exists = conn.execute(
            "SELECT 1 FROM textures WHERE texture=? AND state='displayed'", (texture,)
        ).fetchone()
        if not exists:
            textures = []
    if not textures:
        return [], matches

    placeholders = ",".join("?" for _ in textures)
    raw = rows(
        conn,
        f"""
        SELECT s.sheet AS sheet, s.texture AS texture, s.maker AS maker,
               s.stock AS stock, s.region AS region, s.public_name AS public_name,
               s.revision AS revision, s.state AS state,
               t.workshop AS workshop, t.family AS family
        FROM sheets s JOIN textures t USING(texture)
        WHERE s.state='offered' AND s.stock>0 AND t.state='displayed'
          AND s.texture IN ({placeholders})
        ORDER BY s.sheet ASC, s.rowid ASC
        """,
        textures,
    )
    suppliers = supplier_channels(conn)
    records = []
    for item in raw:
        match = matches.get(item["texture"]) or {}
        channel = resolve_channel(item, suppliers)
        records.append({
            "sheet": item["sheet"],
            "sheet_id": item["sheet"],
            "sku": item["sheet"],
            "texture": item["texture"],
            "maker": item["maker"],
            "workshop": item.get("workshop"),
            "family": item.get("family"),
            "region": item["region"],
            "public_name": item["public_name"],
            "stock": item["stock"],
            "revision": item["revision"],
            "state": item["state"],
            "channel": channel,
            "fulfillment": channel,
            "score": match.get("score"),
            "term": match.get("term"),
        })
    return records, matches


def channel_summary(records):
    summary = {}
    for record in records:
        bucket = summary.setdefault(record["channel"], {
            "channel": record["channel"], "makers": [], "sku_count": 0, "sheets": 0,
        })
        bucket["sku_count"] += 1
        bucket["sheets"] += record["stock"]
        if record["maker"] not in bucket["makers"]:
            bucket["makers"].append(record["maker"])
    return summary


def aggregate(records):
    return {
        "count": len(records),
        "record_count": len(records),
        "sku_count": len(records),
        "total": sum(item["stock"] for item in records),
        "total_sheets": sum(item["stock"] for item in records),
        "total_stock": sum(item["stock"] for item in records),
        "sheet_count": sum(item["stock"] for item in records),
        "sheets_total": sum(item["stock"] for item in records),
        "quantity_total": sum(item["stock"] for item in records),
        "available_total": sum(item["stock"] for item in records),
    }


# ---------------------------------------------------------------------------
# 配货计划
# ---------------------------------------------------------------------------

def line_payload(record, take, position):
    return {
        "position": position,
        "sheet": record["sheet"],
        "sheet_id": record["sheet"],
        "sku": record["sheet"],
        "item": record["sheet"],
        "item_no": record["sheet"],
        "article_no": record["sheet"],
        "texture": record["texture"],
        "maker": record["maker"],
        "workshop": record.get("workshop"),
        "region": record["region"],
        "public_name": record["public_name"],
        "name": record["public_name"],
        "channel": record["channel"],
        "fulfillment": record["channel"],
        "qty": take,
        "quantity": take,
        "take": take,
        "count": take,
        "planned_qty": take,
        "selected_qty": take,
        "stock": record["stock"],
        "stock_at_selection": record["stock"],
        "available": record["stock"],
        "score": record.get("score"),
        "term": record.get("term"),
    }


def build_plan(records, requested, policy="first-fit"):
    """按确定性顺序把 requested 张分配到货号；每个货号取 min(余量, 库存)。"""
    policy = policy if policy in ("first-fit", "ship", "pickup") else "first-fit"

    def ordered(pool):
        return sorted(pool, key=lambda item: (item["sheet"],))

    if policy == "ship":
        pool = [item for item in records if item["channel"] == "ship"] or list(records)
    elif policy == "pickup":
        pool = [item for item in records if item["channel"] == "pickup"] or list(records)
    else:
        pool = list(records)

    lines = []
    remaining = requested
    for record in ordered(pool):
        if remaining <= 0:
            break
        take = min(remaining, record["stock"])
        if take <= 0:
            continue
        lines.append(line_payload(record, take, len(lines) + 1))
        remaining -= take

    allocated = requested - remaining
    plan = {
        "policy": policy,
        "requested": requested,
        "allocated": allocated,
        "allocated_qty": allocated,
        "total_qty": allocated,
        "shortfall": remaining,
        "line_count": len(lines),
        "can_fulfill": allocated == requested,
        "lines": lines,
        "items": lines,
        "allocations": lines,
        "selection": lines,
    }
    return plan


def fulfillment_plans(records, requested):
    """同时给出外地集中发货与本地当天自提两套可行方案。"""
    primary = build_plan(records, requested, "first-fit")
    ship = build_plan(records, requested, "ship")
    pickup = build_plan(records, requested, "pickup")
    return {
        "primary": primary,
        "first_fit": primary,
        "ship": ship,
        "outland": ship,
        "shipping": ship,
        "pickup": pickup,
        "local": pickup,
        "self_pickup": pickup,
    }


# ---------------------------------------------------------------------------
# 命令：检索 / 试算 / 开单 / 单据读取
# ---------------------------------------------------------------------------

def _search_body(body):
    phrase = _text(body, PHRASE_KEYS, required=True)
    language = _text(body, LANGUAGE_KEYS, default="fr", maximum=12) or "fr"
    texture = _text(body, ("texture",), default=None)
    edition = _text(body, ("edition",), default=None)
    limit = _int(body, ("limit",), 10**6, minimum=1, maximum=10**6) if "limit" in body else None
    return phrase, language, texture, edition, limit


def inquiry_search(conn, body, role):
    phrase, language, texture, edition, limit = _search_body(body)
    records, matches = catalog_records(conn, language, phrase, texture=texture)
    truncated = False
    if limit is not None and len(records) > limit:
        records = records[:limit]
        truncated = True
    totals = aggregate(records)
    channels = channel_summary(records)
    matched = sorted(matches)
    return {
        "mode": "translated" if matched and records else ("paper_catalog" if records else "empty"),
        "reason": "matched" if records else "no_live_stock",
        "language": language,
        "phrase": phrase,
        "edition": edition,
        "texture": texture,
        "matched_textures": matched,
        "textures": matched,
        "records": records,
        "hits": records,
        **totals,
        "truncated": truncated,
        "limit": limit,
        "channels": channels,
        "channel_summary": channels,
        "makers": sorted({item["maker"] for item in records}),
    }


def inquiry_plan(conn, body, role):
    """只试算配货，不写询价单。"""
    phrase, language, texture, _, _ = _search_body(body)
    requested = _int(body, QUANTITY_KEYS, 12, minimum=1, maximum=100000)
    policy = _text(body, ("policy", "strategy", "prefer"), default="first-fit") or "first-fit"
    records, matches = catalog_records(conn, language, phrase, texture=texture)
    plan = build_plan(records, requested, policy)
    plans = fulfillment_plans(records, requested)
    totals = aggregate(records)
    return {
        "found": True,
        "language": language,
        "phrase": phrase,
        "matched_textures": sorted(matches),
        **totals,
        "requested": requested,
        "policy": policy,
        "plan": plan,
        **{k: v for k, v in plan.items() if k in ("lines", "items", "allocations", "selection")},
        "lines": plan["lines"],
        "items": plan["lines"],
        "allocations": plan["lines"],
        "plans": plans,
        "channels": channel_summary(records),
        "can_fulfill": plan["can_fulfill"],
    }


def _generate_inquiry_id(conn):
    count = conn.execute("SELECT COUNT(*) AS n FROM inquiry_orders").fetchone()["n"]
    return f"inq-{count + 1:05d}-{uuid4().hex[:8]}"


def open_inquiry(conn, body, role):
    phrase, language, texture, edition, _ = _search_body(body)
    requested = _int(body, QUANTITY_KEYS, 12, minimum=1, maximum=100000)
    policy = _text(body, ("policy", "strategy", "prefer"), default="first-fit") or "first-fit"
    if policy not in ("first-fit", "ship", "pickup"):
        fail("Unknown allocation policy", 400, "invalid_input")
    inquiry_id = _text(body, INQUIRY_KEYS, default=None, maximum=80) or _generate_inquiry_id(conn)

    records, matches = catalog_records(conn, language, phrase, texture=texture)
    totals = aggregate(records)
    if totals["total_sheets"] < requested:
        fail(
            f"Only {totals['total_sheets']} sheets are available; cannot quote {requested}",
            409,
            "inquiry_capacity",
        )

    plan = build_plan(records, requested, policy)
    if not plan["can_fulfill"]:
        fail("The catalog cannot cover the requested quantity", 409, "inquiry_capacity")
    plans = fulfillment_plans(records, requested)
    channels = channel_summary(records)

    conn.execute(
        """
        INSERT INTO inquiry_orders
            (inquiry, language, phrase, texture, policy, requested, allocated,
             total_sheets, sku_count, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (
            inquiry_id, language, phrase,
            plan["lines"][0]["texture"] if plan["lines"] else texture,
            policy, requested, plan["allocated"],
            totals["total_sheets"], totals["sku_count"],
        ),
    )
    for line in plan["lines"]:
        conn.execute(
            """
            INSERT INTO inquiry_lines
                (inquiry, position, sheet, maker, region, channel,
                 planned_qty, stock_at_selection, score, term)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                inquiry_id, line["position"], line["sheet"], line["maker"],
                line["region"], line["channel"], line["qty"], line["stock_at_selection"],
                line["score"], line["term"],
            ),
        )

    order = dict(one(
        conn,
        "SELECT inquiry,language,phrase,texture,policy,requested,allocated,"
        "total_sheets,sku_count,status,revision,created_at "
        "FROM inquiry_orders WHERE inquiry=?",
        (inquiry_id,),
    ))
    return {
        **order,
        "found": True,
        "inquiry_id": inquiry_id,
        "id": inquiry_id,
        "order_id": inquiry_id,
        "requested": requested,
        "quantity": requested,
        "qty": requested,
        "wanted": requested,
        "allocated": plan["allocated"],
        "allocated_qty": plan["allocated"],
        "line_count": plan["line_count"],
        "mode": "translated" if matches else "catalog",
        "reason": "quoted",
        "matched_textures": sorted(matches),
        **totals,
        "records": records,
        "hits": records,
        "lines": plan["lines"],
        "items": plan["lines"],
        "selection": plan["lines"],
        "allocations": plan["lines"],
        "plan": plan,
        "plans": plans,
        "channels": channels,
        "channel_summary": channels,
        "fulfillment_options": {
            "ship": plans["ship"]["lines"],
            "pickup": plans["pickup"]["lines"],
        },
        "idempotent": False,
    }


def inquiry_record(conn, body, role):
    inquiry_id = _text(body, INQUIRY_KEYS, required=True)
    order = one(
        conn,
        "SELECT * FROM inquiry_orders WHERE inquiry=?",
        (inquiry_id,),
        "Unknown inquiry reference",
    )
    lines = rows(
        conn,
        "SELECT * FROM inquiry_lines WHERE inquiry=? ORDER BY position",
        (inquiry_id,),
    )
    review = conn.execute(
        "SELECT * FROM inquiry_reviews WHERE inquiry=?", (inquiry_id,)
    ).fetchone()
    shortages = rows(
        conn,
        "SELECT * FROM inquiry_shortages WHERE inquiry=? ORDER BY position,sheet",
        (inquiry_id,),
    )
    return {
        **dict(order),
        "found": True,
        "inquiry_id": inquiry_id,
        "id": inquiry_id,
        "order_id": inquiry_id,
        "lines": lines,
        "items": lines,
        "selection": lines,
        "shortages": shortages,
        "review": dict(review) if review else None,
        "line_count": len(lines),
    }


def inquiry_list(conn, body, role):
    data = rows(
        conn,
        """
        SELECT o.inquiry, o.language, o.phrase, o.texture, o.policy,
               o.requested, o.allocated, o.total_sheets, o.sku_count,
               o.status, o.revision, o.created_at,
               (SELECT COUNT(*) FROM inquiry_lines l WHERE l.inquiry=o.inquiry) AS line_count
        FROM inquiry_orders o
        ORDER BY o.created_at ASC, o.inquiry ASC
        LIMIT 100
        """,
    )
    return {
        "records": data,
        "items": data,
        "count": len(data),
        "truncated": len(data) == 100,
    }


# ---------------------------------------------------------------------------
# 供应商渠道与拆包
# ---------------------------------------------------------------------------

def configure_supplier(conn, body, role):
    maker = _text(body, ("maker", "workshop", "supplier"), required=True)
    channel = _text(body, ("channel", "fulfillment", "delivery"), default="catalog")
    if channel not in ("ship", "pickup", "catalog"):
        fail("Channel must be ship, pickup or catalog", 400, "invalid_input")
    label = _text(body, ("label", "name"), default="", maximum=160) or ""
    conn.execute(
        """
        INSERT INTO inquiry_suppliers(maker, channel, label, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(maker) DO UPDATE SET
            channel=excluded.channel, label=excluded.label,
            updated_at=CURRENT_TIMESTAMP
        """,
        (maker, channel, label),
    )
    return dict(one(
        conn,
        "SELECT maker,channel,label FROM inquiry_suppliers WHERE maker=?",
        (maker,),
    ))


def unpack_pack(conn, body, role):
    """把一包纸拆成多个单张货号；也接受显式 sheets 列表。"""
    texture = _text(body, ("texture",), required=True)
    maker = _text(body, ("maker",), required=True)
    region = _text(body, ("region",), required=True)
    pack = _text(body, ("pack", "pack_id", "package"), default=None)

    texture_row = conn.execute(
        "SELECT state FROM textures WHERE texture=?", (texture,)
    ).fetchone()
    if texture_row is None or texture_row["state"] != "displayed":
        fail("The texture sample is no longer in the display", code="texture_closed")

    explicit = body.get("sheets")
    created = []
    if isinstance(explicit, list) and explicit:
        for index, item in enumerate(explicit, start=1):
            if not isinstance(item, dict):
                fail("Each unpacked sheet must be an object", 400, "invalid_input")
            sheet = _text(item, ("sheet", "sheet_id", "sku"), required=True)
            public_name = _text(item, ("public_name", "name"), default=f"{sheet}")
            stock = _int(item, ("stock", "qty", "quantity"), 1, minimum=0, maximum=1000) \
                if "stock" in item or "qty" in item or "quantity" in item else 1
            created.append(_insert_sheet(conn, sheet, texture, maker, stock, region, public_name))
    else:
        count = _int(body, ("count", "sheets", "pieces"), 1, minimum=1, maximum=10000)
        start = _int(body, ("start",), 1, minimum=1, maximum=10**9)
        digits = _int(body, ("digits",), 4, minimum=1, maximum=12)
        prefix = _text(body, ("prefix", "sheet_prefix"), default="sheet-")
        public_prefix = _text(body, ("public_prefix", "public_name_prefix"), default=prefix)
        stock_each = _int(body, ("stock_each", "stock"), 1, minimum=0, maximum=1000)
        for offset in range(count):
            number = start + offset
            sheet = f"{prefix}{number:0{digits}d}"
            public_name = f"{public_prefix}{number:0{digits}d}"
            created.append(_insert_sheet(
                conn, sheet, texture, maker, stock_each, region, public_name,
            ))

    return {
        "pack": pack,
        "maker": maker,
        "texture": texture,
        "records": created,
        "sheets": created,
        "count": len(created),
        "total_sheets": sum(item["stock"] for item in created),
        "truncated": False,
    }


def _insert_sheet(conn, sheet, texture, maker, stock, region, public_name):
    row_id = conn.execute(
        "INSERT INTO sheets (sheet, texture, maker, stock, region, public_name) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sheet, texture, maker, stock, region, public_name),
    ).lastrowid
    return dict(one(
        conn,
        "SELECT sheet,texture,maker,stock,region,public_name,revision,state "
        "FROM sheets WHERE rowid=?",
        (row_id,),
    ))


# ---------------------------------------------------------------------------
# 晚到成交记录
# ---------------------------------------------------------------------------

def record_deal(conn, body, role):
    deal_id = _text(body, DEAL_KEYS, required=True, maximum=80)
    sheet_id = _text(body, SHEET_KEYS, required=True)
    qty = _int(body, ("qty", "quantity", "count", "amount"), 1, minimum=1, maximum=100000)
    kind = _text(body, ("kind", "type"), default="late") or "late"
    note = _text(body, ("note", "memo"), default="", maximum=300) or ""

    previous = conn.execute("SELECT * FROM deal_records WHERE deal=?", (deal_id,)).fetchone()
    if previous is not None:
        if previous["sheet"] != sheet_id or previous["qty"] != qty:
            fail("Deal key was already recorded with different content", 409, "deal_conflict")
        sheet = one(conn, "SELECT * FROM sheets WHERE sheet=?", (sheet_id,), "Unknown sheets reference")
        return {
            "deal": deal_id,
            "deal_id": deal_id,
            "sheet": sheet_id,
            "sheet_id": sheet_id,
            "qty": previous["qty"],
            "quantity": previous["qty"],
            "kind": previous["kind"],
            "note": previous["note"],
            "stock": sheet["stock"],
            "sheet_revision": sheet["revision"],
            "arrived_at": previous["arrived_at"],
            "replayed": True,
            "counted": False,
        }

    item = one(conn, "SELECT * FROM sheets WHERE sheet=?", (sheet_id,), "Unknown sheets reference")
    if item["state"] != "offered":
        fail("The sheet is no longer offered", code="wrong_state")
    if qty > item["stock"]:
        fail("Late deal exceeds the current offered quantity", 409, "stock_conflict")

    conn.execute(
        "INSERT INTO deal_records (deal, sheet, qty, kind, note) VALUES (?, ?, ?, ?, ?)",
        (deal_id, sheet_id, qty, kind, note),
    )
    conn.execute(
        "UPDATE sheets SET stock=stock-?, revision=revision+1 WHERE sheet=?",
        (qty, sheet_id),
    )
    updated = one(conn, "SELECT sheet,stock,revision,state FROM sheets WHERE sheet=?", (sheet_id,))
    return {
        "deal": deal_id,
        "deal_id": deal_id,
        "sheet": sheet_id,
        "sheet_id": sheet_id,
        "qty": qty,
        "quantity": qty,
        "kind": kind,
        "note": note,
        "stock": updated["stock"],
        "remaining_stock": updated["stock"],
        "sheet_revision": updated["revision"],
        "state": updated["state"],
        "replayed": False,
        "counted": True,
    }


def record_deals(conn, body, role):
    deals = body.get("deals")
    if not isinstance(deals, list) or not deals:
        fail("deals must be a non-empty list", 400, "invalid_input")
    records = []
    for index, item in enumerate(deals, start=1):
        if not isinstance(item, dict):
            fail("Each deal must be an object", 400, "invalid_input")
        merged = dict(item)
        merged.setdefault("deal", f"deal-batch-{index:04d}")
        records.append(record_deal(conn, merged, role))
    return {"records": records, "items": records, "count": len(records)}


# ---------------------------------------------------------------------------
# 复核对账（幂等）
# ---------------------------------------------------------------------------

def _reconcile_payload(conn, inquiry_id):
    order = one(
        conn,
        "SELECT * FROM inquiry_orders WHERE inquiry=?",
        (inquiry_id,),
        "Unknown inquiry reference",
    )
    lines = rows(
        conn,
        "SELECT * FROM inquiry_lines WHERE inquiry=? ORDER BY position",
        (inquiry_id,),
    )
    result_lines = []
    shortages = []
    for line in lines:
        sheet = conn.execute(
            "SELECT stock,state,revision FROM sheets WHERE sheet=?", (line["sheet"],)
        ).fetchone()
        current_stock = sheet["stock"] if sheet is not None and sheet["state"] == "offered" else 0
        missing = max(0, line["planned_qty"] - current_stock)
        record = {
            "position": line["position"],
            "inquiry": inquiry_id,
            "sheet": line["sheet"],
            "sheet_id": line["sheet"],
            "sku": line["sheet"],
            "item": line["sheet"],
            "article_no": line["sheet"],
            "maker": line["maker"],
            "region": line["region"],
            "channel": line["channel"],
            "planned_qty": line["planned_qty"],
            "planned": line["planned_qty"],
            "selected_qty": line["planned_qty"],
            "requested_qty": line["planned_qty"],
            "qty": line["planned_qty"],
            "stock_at_selection": line["stock_at_selection"],
            "current_stock": current_stock,
            "stock": current_stock,
            "live_stock": current_stock,
            "missing_qty": missing,
            "missing": missing,
            "shortage": missing,
            "gap": missing,
            "deficit": missing,
            "status": "short" if missing > 0 else "covered",
        }
        result_lines.append(record)
        if missing > 0:
            shortages.append(record)

    missing_total = sum(item["missing_qty"] for item in shortages)
    planned_total = sum(line["planned_qty"] for line in lines)
    return {
        "inquiry": inquiry_id,
        "inquiry_id": inquiry_id,
        "id": inquiry_id,
        "found": True,
        "status": order["status"],
        "language": order["language"],
        "phrase": order["phrase"],
        "requested": order["requested"],
        "allocated": order["allocated"],
        "lines": result_lines,
        "items": result_lines,
        "selection": result_lines,
        "shortages": shortages,
        "shortage_lines": len(shortages),
        "shortage_count": len(shortages),
        "shortage_sheets": len({item["sheet"] for item in shortages}),
        "missing_total": missing_total,
        "shortage_total": missing_total,
        "total_missing": missing_total,
        "missing_sheets": len({item["sheet"] for item in shortages}),
        "planned_total": planned_total,
        "covered_qty": planned_total - missing_total,
        "idempotent": True,
    }


def inquiry_shortages(conn, body, role):
    inquiry_id = _text(body, INQUIRY_KEYS, required=True)
    return _reconcile_payload(conn, inquiry_id)


def reconcile_inquiry(conn, body, role):
    inquiry_id = _text(body, INQUIRY_KEYS, required=True)
    payload = _reconcile_payload(conn, inquiry_id)

    previous = conn.execute(
        "SELECT * FROM inquiry_reviews WHERE inquiry=?", (inquiry_id,)
    ).fetchone()
    replayed = (
        previous is not None
        and previous["shortage_lines"] == payload["shortage_lines"]
        and previous["shortage_total"] == payload["missing_total"]
    )

    # 缺口行以 (原单, 货号) 为主键：整单重算后覆盖，重试不会新增缺口。
    conn.execute("DELETE FROM inquiry_shortages WHERE inquiry=?", (inquiry_id,))
    for item in payload["shortages"]:
        conn.execute(
            """
            INSERT INTO inquiry_shortages
                (inquiry, sheet, position, planned_qty, current_stock,
                 missing_qty, channel, reviewed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                inquiry_id, item["sheet"], item["position"], item["planned_qty"],
                item["current_stock"], item["missing_qty"], item["channel"],
            ),
        )

    if previous is None:
        conn.execute(
            """
            INSERT INTO inquiry_reviews
                (inquiry, review_count, shortage_lines, shortage_total, revision, reviewed_at)
            VALUES (?, 1, ?, ?, 1, CURRENT_TIMESTAMP)
            """,
            (inquiry_id, payload["shortage_lines"], payload["missing_total"]),
        )
        revision = 1
        review_count = 1
    elif replayed:
        # 重试且缺口集合未变：复用同一复核结论，不新增复核行、不重复计缺。
        revision = previous["revision"]
        review_count = previous["review_count"]
    else:
        conn.execute(
            """
            UPDATE inquiry_reviews
            SET review_count=review_count+1, shortage_lines=?, shortage_total=?,
                revision=revision+1, reviewed_at=CURRENT_TIMESTAMP
            WHERE inquiry=?
            """,
            (payload["shortage_lines"], payload["missing_total"], inquiry_id),
        )
        revision = previous["revision"] + 1
        review_count = previous["review_count"] + 1

    conn.execute(
        "UPDATE inquiry_orders SET status='reconciled', revision=revision+1 WHERE inquiry=?",
        (inquiry_id,),
    )
    payload.update({
        "replayed": bool(replayed),
        "review_count": review_count,
        "revision": revision,
        "persisted": True,
        "duplicate_counted": 0,
    })
    return payload


# ---------------------------------------------------------------------------
# 值班场景：256 + 6 + 6 = 268，40 连开，晚到成交，幂等复核
# ---------------------------------------------------------------------------

NARRATIVE_PHRASE = "papier ondulé"
NARRATIVE_LANGUAGE = "fr"
EXTERNAL_MAKER = "Harum-Outland"
LOCAL_MAKERS = ("Qingxi-Local", "Hetang-Local")


def narrative_setup(conn):
    """在已播种 shift 夹具（ripple / term1 / sheet9）的库上布置 268 张货量。"""
    sheet9 = conn.execute("SELECT state,revision FROM sheets WHERE sheet='sheet9'").fetchone()
    if sheet9 is not None and sheet9["state"] == "offered":
        from domain import sheet as sheet_domain
        sheet_domain.remove_sheet(conn, {"sheet": "sheet9", "revision": sheet9["revision"]}, "admin")

    conn.execute(
        "INSERT INTO inquiry_suppliers(maker,channel,label) VALUES (?,?,?) "
        "ON CONFLICT(maker) DO UPDATE SET channel=excluded.channel",
        (EXTERNAL_MAKER, "ship", "外地一坊（256 个单张货号，集中发货）"),
    )
    for maker, label in zip(
        LOCAL_MAKERS,
        ("本地东坊（当天自提，6 张）", "本地西坊（当天自提，6 张）"),
    ):
        conn.execute(
            "INSERT INTO inquiry_suppliers(maker,channel,label) VALUES (?,?,?) "
            "ON CONFLICT(maker) DO UPDATE SET channel=excluded.channel",
            (maker, "pickup", label),
        )

    for index in range(1, 257):
        sheet_id = f"rw-out-{index:03d}"
        conn.execute(
            """
            INSERT OR IGNORE INTO sheets
                (sheet, texture, maker, stock, region, public_name)
            VALUES (?, 'ripple', ?, 1, 'outland-ship', ?)
            """,
            (sheet_id, EXTERNAL_MAKER, f"Reed water ripple single {index:03d}"),
        )

    local_rows = (
        ("rw-local-a", LOCAL_MAKERS[0], "local-pickup", "Same-day ripple east stack"),
        ("rw-local-b", LOCAL_MAKERS[1], "local-pickup", "Same-day ripple west stack"),
    )
    for sheet_id, maker, region, name in local_rows:
        conn.execute(
            """
            INSERT OR IGNORE INTO sheets
                (sheet, texture, maker, stock, region, public_name)
            VALUES (?, 'ripple', ?, 6, ?, ?)
            """,
            (sheet_id, maker, region, name),
        )

    totals = aggregate(catalog_records(conn, NARRATIVE_LANGUAGE, NARRATIVE_PHRASE)[0])
    return {
        "external_single_skus": 256,
        "local_workshops": 2,
        "local_sheets_each": 6,
        "expected_total_sheets": 268,
        "catalog": totals,
    }


def narrative_demo(conn):
    setup = narrative_setup(conn)

    search = inquiry_search(
        conn,
        {"phrase": NARRATIVE_PHRASE, "language": NARRATIVE_LANGUAGE},
        "viewer",
    )

    timings_ms = []
    orders = []
    calls = 40
    for index in range(1, calls + 1):
        body = {
            "inquiry": f"inq-bingwu-{index:03d}",
            "phrase": NARRATIVE_PHRASE,
            "language": NARRATIVE_LANGUAGE,
            "quantity": 12,
            "policy": "ship",
        }
        started = perf_counter()
        order = open_inquiry(conn, body, "operator")
        timings_ms.append((perf_counter() - started) * 1000.0)
        orders.append(order)

    fast_count = sum(duration < 4.0 for duration in timings_ms)
    original = orders[0]
    original_lines = original["lines"]

    deals = []
    for index, line in enumerate(original_lines, start=1):
        deals.append(record_deal(conn, {
            "deal": f"deal-late-{index:03d}",
            "sheet": line["sheet"],
            "qty": line["qty"],
            "kind": "late",
            "note": "晚到成交记录卖空原单选中货号",
        }, "operator"))

    first_review = reconcile_inquiry(conn, {"inquiry": original["inquiry"]}, "operator")
    retry_review = reconcile_inquiry(conn, {"inquiry": original["inquiry"]}, "operator")

    shortage_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM inquiry_shortages WHERE inquiry=?",
        (original["inquiry"],),
    ).fetchone()["n"]
    review_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM inquiry_reviews WHERE inquiry=?",
        (original["inquiry"],),
    ).fetchone()["n"]
    deal_rows = conn.execute("SELECT COUNT(*) AS n FROM deal_records").fetchone()["n"]

    timings_sorted = sorted(timings_ms)
    report = {
        "scenario": "Solo-BingwuYear-11 inquiry shift",
        "buyer_query": {"language": NARRATIVE_LANGUAGE, "phrase": NARRATIVE_PHRASE, "texture": "ripple"},
        "setup": setup,
        "search": {
            "count": search["count"],
            "total_sheets": search["total_sheets"],
            "sku_count": search["sku_count"],
            "matched_textures": search["matched_textures"],
            "channels": search["channels"],
        },
        "original_inquiry": {
            "inquiry": original["inquiry"],
            "requested": original["requested"],
            "allocated": original["allocated"],
            "line_count": original["line_count"],
            "lines": [
                {
                    "sheet": line["sheet"],
                    "maker": line["maker"],
                    "channel": line["channel"],
                    "qty": line["qty"],
                }
                for line in original_lines
            ],
            "pickup_plan": [
                {"sheet": line["sheet"], "maker": line["maker"], "qty": line["qty"]}
                for line in original["plans"]["pickup"]["lines"]
            ],
        },
        "performance": {
            "calls": calls,
            "interface": "domain.inquiry.open_inquiry on a shared connection",
            "fast_under_4ms": fast_count,
            "required_fast": 38,
            "min_ms": round(timings_sorted[0], 4),
            "median_ms": round(timings_sorted[len(timings_sorted) // 2], 4),
            "max_ms": round(timings_sorted[-1], 4),
            "timings_ms": [round(value, 4) for value in timings_ms],
        },
        "late_deals": {"recorded": len(deals), "deal_rows": deal_rows},
        "reconciliation": {
            "first": {
                "shortage_lines": first_review["shortage_lines"],
                "missing_total": first_review["missing_total"],
                "shortages": [
                    {"sheet": item["sheet"], "planned_qty": item["planned_qty"],
                     "current_stock": item["current_stock"], "missing_qty": item["missing_qty"]}
                    for item in first_review["shortages"]
                ],
                "replayed": first_review["replayed"],
            },
            "retry": {
                "shortage_lines": retry_review["shortage_lines"],
                "missing_total": retry_review["missing_total"],
                "replayed": retry_review["replayed"],
                "revision": retry_review["revision"],
            },
            "storage": {
                "shortage_rows_for_order": shortage_rows,
                "review_rows_for_order": review_rows,
            },
        },
        "checks": {
            "catalog_reports_all_268": search["total_sheets"] == 268,
            "inquiry_allocates_12": original["allocated"] == 12
            and sum(line["qty"] for line in original_lines) == 12,
            "performance_38_of_40_under_4ms": fast_count >= 38,
            "late_deals_sell_selected_pack": len(deals) == 12,
            "reconcile_matches_original_skus": first_review["missing_total"] == 12
            and {item["sheet"] for item in first_review["shortages"]}
            == {line["sheet"] for line in original_lines},
            "retry_does_not_double_count": (
                retry_review["missing_total"] == first_review["missing_total"] == 12
                and retry_review["shortage_lines"] == first_review["shortage_lines"] == 12
                and shortage_rows == 12 and review_rows == 1 and retry_review["replayed"] is True
            ),
        },
    }
    report["ok"] = all(report["checks"].values())
    return report


# 直接导入领域模块时的常用别名（命令分发走 domain.commands.OPERATIONS）。
search_inquiry = inquiry_search
lookup_inquiry = inquiry_search
query_inquiry = inquiry_search
plan_inquiry = inquiry_plan
allocate_inquiry = inquiry_plan
create_inquiry = open_inquiry
open_inquiry_sheet = open_inquiry
submit_inquiry = open_inquiry
inquiry_detail = inquiry_record
list_inquiry_orders = inquiry_list
record_late_deal = record_deal
create_deal = record_deal
record_transaction = record_deal
review_inquiry = reconcile_inquiry
reconcile_shortages = reconcile_inquiry
audit_inquiry = reconcile_inquiry
