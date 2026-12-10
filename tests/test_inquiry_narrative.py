"""Solo-BingwuYear-11 值班场景回归：

法语水波纹纸 256 个外地单张货号 + 本地两坊各 6 张 = 268；
询价单报全量并给出 12 张配货；40 连开的检索热路径满足 4ms 门禁；
晚到成交卖空原单货号后，复核对账按原单匹配缺口且重试不重复计缺。
"""
import time

from runtime import storage
from domain import inquiry
from tests.base import ScenarioCase


class InquiryNarrativeTests(ScenarioCase):
    def setUp(self):
        super().setUp()
        with storage.transaction(self.db) as conn:
            self.setup = inquiry.narrative_setup(conn)

    def test_catalog_reports_all_268_sheets_beyond_the_old_20_cap(self):
        response = self.call(
            "inquiry-search",
            {"phrase": "papier ondulé", "language": "fr"},
            role="viewer",
        )
        self.assertEqual(response["mode"], "translated")
        self.assertEqual(response["matched_textures"], ["ripple"])
        # 256 个单张货号（库存 1）+ 本地两个货号（库存各 6）。
        self.assertEqual(response["count"], 258)
        self.assertEqual(response["total_sheets"], 268)
        self.assertEqual(response["total"], 268)
        self.assertFalse(response["truncated"])
        sheets = {row["sheet"]: row for row in response["records"]}
        self.assertEqual(len(sheets), 258)
        self.assertEqual(sheets["rw-out-001"]["stock"], 1)
        self.assertEqual(sheets["rw-out-256"]["stock"], 1)
        self.assertEqual(sheets["rw-local-a"]["stock"], 6)
        self.assertEqual(sheets["rw-local-b"]["stock"], 6)
        # 渠道归类：外地一家集中发货，本地两坊当天自提。
        self.assertEqual(sheets["rw-out-001"]["channel"], "ship")
        self.assertEqual(sheets["rw-local-a"]["channel"], "pickup")
        self.assertEqual(response["channels"]["ship"]["sheets"], 256)
        self.assertEqual(response["channels"]["pickup"]["sheets"], 12)
        self.assertEqual(response["channels"]["pickup"]["makers"],
                         ["Qingxi-Local", "Hetang-Local"])

    def test_published_french_lookup_no_longer_truncates_at_20(self):
        self.call("score-locale", {"language": "fr"}, role="operator", key="score")
        self.call(
            "publish-locale",
            {"edition": "edition7", "language": "fr", "minimum": 1, "threshold": 0.8},
            role="admin",
        )
        lookup = self.call(
            "fair-lookup",
            {"edition": "edition7", "phrase": "papier ondulé"},
            role="viewer",
        )
        self.assertEqual(lookup["mode"], "translated")
        self.assertEqual(len(lookup["hits"]), 258)
        self.assertEqual(lookup["total"], 258)

    def test_open_inquiry_lists_12_pickable_skus_and_quantities(self):
        order = self.call(
            "open-inquiry",
            {"inquiry": "inq-buyer-12", "phrase": "papier ondulé", "language": "fr",
             "quantity": 12, "policy": "ship"},
            role="operator",
        )
        self.assertEqual(order["inquiry"], "inq-buyer-12")
        self.assertEqual(order["requested"], 12)
        self.assertEqual(order["allocated"], 12)
        lines = order["lines"]
        self.assertEqual(sum(line["qty"] for line in lines), 12)
        self.assertEqual(len(lines), 12)
        # 外地 256 张拆成单张货号：集中发货方案取 12 个不同货号、每个 1 张。
        self.assertEqual([line["sheet"] for line in lines],
                         [f"rw-out-{i:03d}" for i in range(1, 13)])
        self.assertTrue(all(line["qty"] == 1 for line in lines))
        self.assertTrue(all(line["channel"] == "ship" for line in lines))
        # 本地自提方案：两坊各取 6 张。
        pickup = order["plans"]["pickup"]["lines"]
        self.assertEqual({(line["sheet"], line["qty"]) for line in pickup},
                         {("rw-local-a", 6), ("rw-local-b", 6)})
        self.assertEqual(sum(line["qty"] for line in pickup), 12)
        # 原单可回读。
        record = self.call("inquiry-record", {"inquiry": "inq-buyer-12"}, role="viewer")
        self.assertEqual(record["found"], True)
        self.assertEqual(len(record["lines"]), 12)
        listed = self.call("inquiry-list", {}, role="viewer")
        self.assertEqual(listed["count"], 1)

    def test_roles_for_inquiry_commands(self):
        self.call("inquiry-search", {"phrase": "papier ondulé"}, role="viewer")
        self.rejected(
            403, "open-inquiry",
            {"phrase": "papier ondulé", "quantity": 12},
            role="viewer", code="forbidden",
        )
        self.rejected(
            403, "reconcile-inquiry", {"inquiry": "nope"},
            role="viewer", code="forbidden",
        )
        self.call(
            "open-inquiry",
            {"inquiry": "inq-role", "phrase": "papier ondulé", "quantity": 12},
            role="operator",
        )
        self.call("reconcile-inquiry", {"inquiry": "inq-role"}, role="operator")

    def test_forty_consecutive_inquiries_meet_four_millisecond_gate(self):
        conn = storage.connect(self.db)
        try:
            # 预热一次，模拟“拆包后”的热目录。
            inquiry.inquiry_search(conn, {"phrase": "papier ondulé"}, "viewer")
            timings = []
            for index in range(1, 41):
                body = {
                    "inquiry": f"inq-perf-{index:03d}",
                    "phrase": "papier ondulé",
                    "language": "fr",
                    "quantity": 12,
                    "policy": "first-fit",
                }
                started = time.perf_counter()
                inquiry.open_inquiry(conn, body, "operator")
                timings.append((time.perf_counter() - started) * 1000.0)
            conn.commit()
        finally:
            conn.close()
        fast = sum(duration < 4.0 for duration in timings)
        self.assertGreaterEqual(fast, 38, msg=f"only {fast}/40 calls under 4ms: {timings}")
        listed = self.call("inquiry-list", {}, role="operator")
        self.assertEqual(listed["count"], 40)

    def test_late_deals_and_review_retry_do_not_double_count_shortages(self):
        order = self.call(
            "open-inquiry",
            {"inquiry": "inq-original", "phrase": "papier ondulé", "language": "fr",
             "quantity": 12, "policy": "ship"},
            role="operator",
        )
        selected = [line["sheet"] for line in order["lines"]]
        # 晚到的 12 条成交记录把原单选中的一包单张货号逐张卖空。
        for index, sheet in enumerate(selected, start=1):
            deal = self.call(
                "record-deal",
                {"deal": f"deal-late-{index:03d}", "sheet": sheet, "qty": 1},
                role="operator",
            )
            self.assertEqual(deal["replayed"], False)
            self.assertEqual(deal["stock"], 0)

        first = self.call("reconcile-inquiry", {"inquiry": "inq-original"}, role="operator")
        self.assertEqual(first["shortage_lines"], 12)
        self.assertEqual(first["missing_total"], 12)
        self.assertEqual(first["replayed"], False)
        shortage_sheets = {item["sheet"]: item["missing_qty"] for item in first["shortages"]}
        self.assertEqual(set(shortage_sheets), set(selected))
        self.assertTrue(all(qty == 1 for qty in shortage_sheets.values()))

        # 复核重试：同一原单、同样缺口，不新增、不重复计缺。
        retry = self.call("reconcile-inquiry", {"inquiry": "inq-original"}, role="operator")
        self.assertEqual(retry["missing_total"], 12)
        self.assertEqual(retry["shortage_lines"], 12)
        self.assertEqual(retry["replayed"], True)
        self.assertEqual(
            {(item["sheet"], item["missing_qty"]) for item in retry["shortages"]},
            {(sheet, 1) for sheet in selected},
        )

        # 相同成交记录重试只回放，不再扣库存。
        duplicate = self.call(
            "record-deal",
            {"deal": "deal-late-001", "sheet": selected[0], "qty": 1},
            role="operator",
        )
        self.assertEqual(duplicate["replayed"], True)
        self.assertEqual(duplicate["stock"], 0)

        with storage.connect(self.db) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM inquiry_shortages WHERE inquiry='inq-original'"
                ).fetchone()[0],
                12,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM inquiry_reviews WHERE inquiry='inq-original'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM deal_records").fetchone()[0], 12
            )
            # 外键完整性。
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_reconcile_matches_partial_local_shortage(self):
        # 本地自提方案 6+6：晚到成交只卖掉东坊 4 张，则原单东坊行缺 4、西坊不缺。
        order = self.call(
            "open-inquiry",
            {"inquiry": "inq-local", "phrase": "papier ondulé", "language": "fr",
             "quantity": 12, "policy": "pickup"},
            role="operator",
        )
        east = next(line for line in order["lines"] if line["sheet"] == "rw-local-a")
        west = next(line for line in order["lines"] if line["sheet"] == "rw-local-b")
        self.assertEqual(east["qty"], 6)
        self.assertEqual(west["qty"], 6)
        self.call("record-deal", {"deal": "deal-local-east", "sheet": "rw-local-a", "qty": 4})
        review = self.call("reconcile-inquiry", {"inquiry": "inq-local"}, role="operator")
        by_sheet = {item["sheet"]: item for item in review["lines"]}
        self.assertEqual(by_sheet["rw-local-a"]["missing_qty"], 4)
        self.assertEqual(by_sheet["rw-local-b"]["missing_qty"], 0)
        self.assertEqual(review["missing_total"], 4)
        self.assertEqual([item["sheet"] for item in review["shortages"]], ["rw-local-a"])
