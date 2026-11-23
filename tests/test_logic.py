"""核心算法单元测试（标准库 unittest，无第三方依赖）。"""

import sys
import unittest

sys.path.insert(0, ".")

from app.logic import (  # noqa: E402
    CSVParseError,
    CONFLICT,
    DRY,
    MAX_DETAIL_PAGE,
    MISSING,
    WATER,
    Record,
    compute,
    iter_blocks,
    page_blocks,
    parse_csv,
    result_fingerprint,
)


def r(frame, pri, x0, y0, x1, y1, result):
    return Record(frame=frame, priority=pri, xmin=x0, ymin=y0,
                  xmax=x1, ymax=y1, result=result)


def cell(result_obj, pre, post):
    return result_obj["matrix"][pre - 1][post - 1]


def blocks_of(records, bbox, pre, post):
    """该组合格的全部区块（测试辅助：遍历生成器，便于断言）。"""
    return list(iter_blocks(records, bbox, pre_state=pre, post_state=post))


class ComputeTests(unittest.TestCase):
    def test_basic_dry_to_water_area(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("PA", 5, 0, 0, 100, 100, DRY)],
            "post": [
                r("QA", 5, 0, 0, 60, 100, DRY),
                r("QB", 5, 60, 0, 100, 100, WATER),
            ],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, DRY)["area"], 6000)
        self.assertEqual(cell(out, DRY, WATER)["area"], 4000)
        self.assertTrue(cell(out, DRY, WATER)["is_new_water"])
        self.assertFalse(cell(out, DRY, DRY)["is_new_water"])
        # 每处只计一次：矩阵总面积等于核查范围面积
        total = sum(c["area"] for row in out["matrix"] for c in row)
        self.assertEqual(total, 10000)
        # 下钻明细的坐标与片号
        blocks = blocks_of(records, bbox, DRY, WATER)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(
            (blocks[0]["xmin"], blocks[0]["ymin"], blocks[0]["xmax"], blocks[0]["ymax"]),
            (60, 0, 100, 100),
        )
        self.assertEqual(blocks[0]["post_frames"], ["QB"])
        self.assertEqual(blocks[0]["pre_frames"], ["PA"])

    def test_highest_priority_wins(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("low", 1, 0, 0, 100, 100, WATER),
                r("high", 5, 0, 0, 50, 100, DRY),
            ],
            "post": [r("p", 5, 0, 0, 100, 100, DRY)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, DRY)["area"], 5000)
        self.assertEqual(cell(out, WATER, DRY)["area"], 5000)
        # 高优先级区块明细只应出现 high
        blocks = blocks_of(records, bbox, DRY, DRY)
        self.assertTrue(all(b["pre_frames"] == ["high"] for b in blocks))

    def test_same_priority_conflict_lists_all_frames(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("A", 5, 0, 0, 100, 100, DRY),
                r("B", 5, 0, 0, 40, 40, WATER),  # 同优先级、同处干地+积水
            ],
            "post": [r("P", 5, 0, 0, 100, 100, WATER)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, CONFLICT, WATER)["area"], 1600)
        self.assertEqual(cell(out, DRY, WATER)["area"], 8400)
        blocks = blocks_of(records, bbox, CONFLICT, WATER)
        frames = sorted(f for b in blocks for f in b["pre_frames"])
        self.assertEqual(frames, ["A", "B"])

    def test_missing_when_no_coverage(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("A", 5, 0, 0, 30, 30, DRY)],
            "post": [],
        }
        out = compute(records, bbox)
        # 灾后整期缺判
        self.assertEqual(cell(out, DRY, MISSING)["area"], 900)
        self.assertEqual(cell(out, MISSING, MISSING)["area"], 9100)
        blocks = blocks_of(records, bbox, MISSING, MISSING)
        self.assertTrue(all(b["pre_frames"] == [] and b["post_frames"] == [] for b in blocks))

    def test_exclusion_recomputes_with_remaining_evidence(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("low", 1, 0, 0, 100, 100, WATER),
                r("high", 5, 0, 0, 100, 100, DRY),
            ],
            "post": [r("P", 5, 0, 0, 100, 100, WATER)],
        }
        full = compute(records, bbox)
        self.assertEqual(cell(full, DRY, WATER)["area"], 10000)
        after = compute(records, bbox, exclusions={"pre": ["high"], "post": []})
        # high 被排除后，剩余证据 low（积水）生效
        self.assertEqual(cell(after, WATER, WATER)["area"], 10000)
        self.assertEqual(after["periods"]["pre"]["excluded_frames"], ["high"])
        self.assertEqual(after["periods"]["pre"]["used_frames"], ["low"])

    def test_clipping_to_bbox(self):
        bbox = (10, 10, 90, 90)
        records = {
            "pre": [r("A", 5, 0, 0, 200, 200, DRY)],  # 远大于核查范围
            "post": [r("B", 5, 0, 0, 200, 200, WATER)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, WATER)["area"], 80 * 80)
        self.assertEqual(out["totals"]["bbox_area"], 6400)

    def test_span_invariance_same_record_count(self):
        """记录拓扑相同、跨度放大 1000 倍：网格/区块数相同，面积放大 1e6。"""

        def build(scale):
            bbox = (0, 0, 100 * scale, 100 * scale)
            records = {
                "pre": [r("A", 5, 0, 0, 100 * scale, 100 * scale, DRY)],
                "post": [
                    r("Q1", 5, 0, 0, 60 * scale, 100 * scale, DRY),
                    r("Q2", 5, 60 * scale, 0, 100 * scale, 100 * scale, WATER),
                ],
            }
            return compute(records, bbox)

        small = build(1)
        huge = build(1000)
        self.assertEqual(small["totals"]["grid_cells"], huge["totals"]["grid_cells"])
        self.assertEqual(small["totals"]["block_count"], huge["totals"]["block_count"])
        self.assertEqual(small["totals"]["x_edges"], huge["totals"]["x_edges"])
        self.assertEqual(small["totals"]["y_edges"], huge["totals"]["y_edges"])
        for i in range(4):
            for j in range(4):
                self.assertEqual(
                    huge["matrix"][i][j]["area"],
                    small["matrix"][i][j]["area"] * 1_000_000,
                )

    def test_disjoint_adjacent_rectangles_merge_runs(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("A", 5, 0, 0, 100, 100, DRY)],
            "post": [
                r("Q1", 5, 0, 0, 50, 100, WATER),
                r("Q2", 5, 50, 0, 100, 100, WATER),  # 相邻同状态同片号集合不同
            ],
        }
        out = compute(records, bbox)
        # 片号集合不同，不应合并：两个区块，面积各 5000
        blocks = blocks_of(records, bbox, DRY, WATER)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(sum(b["area"] for b in blocks), 10000)

    def test_identical_frame_dedup_in_detail(self):
        bbox = (0, 0, 10, 10)
        records = {
            "pre": [
                r("A", 5, 0, 0, 10, 10, DRY),
                r("A", 5, 0, 0, 10, 10, DRY),  # 同片号重复行
            ],
            "post": [r("P", 5, 0, 0, 10, 10, WATER)],
        }
        out = compute(records, bbox)
        blocks = blocks_of(records, bbox, DRY, WATER)
        self.assertEqual(blocks[0]["pre_frames"], ["A"])


def many_blocks_records(n=250):
    """构造 ``n`` 个互不相同的灾后片号，产生 n 个 DRY->WATER 区块。

    每个片号覆盖一条独立的窄条（x 区间不重叠），灾前统一干地覆盖全域，
    避免同键合并，从而得到 n 个不同片号集合的区块。
    """
    post = [r(f"Q{i}", 5, i * 10, 0, i * 10 + 10, 100, WATER) for i in range(n)]
    return {"pre": [r("P", 5, 0, 0, n * 10, 100, DRY)], "post": post}, (0, 0, n * 10, 100)


class DetailPagingTests(unittest.TestCase):
    def test_page_cap_is_100_even_if_requested_more(self):
        records, bbox = many_blocks_records(250)
        page = page_blocks(records, bbox, pre_state=DRY, post_state=WATER, limit=10_000)
        self.assertEqual(MAX_DETAIL_PAGE, 100)
        self.assertEqual(len(page["blocks"]), 100)
        self.assertTrue(page["has_more"])
        self.assertIsNotNone(page["next_cursor"])

    def test_paging_covers_every_block_once_in_order(self):
        records, bbox = many_blocks_records(250)
        expected = list(iter_blocks(records, bbox, pre_state=DRY, post_state=WATER))
        self.assertEqual(len(expected), 250)

        collected = []
        cursor = None
        batches = 0
        while True:
            page = page_blocks(
                records, bbox, pre_state=DRY, post_state=WATER,
                cursor=cursor, limit=100,
            )
            batches += 1
            self.assertLessEqual(len(page["blocks"]), 100)
            collected.extend(page["blocks"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            self.assertIsNotNone(cursor)
            self.assertLess(batches, 100)
        # 不重不漏，且顺序与一次性遍历完全一致（沿用既有区块顺序）
        self.assertEqual(collected, expected)

    def test_block_count_in_matrix_matches_paged_total(self):
        records, bbox = many_blocks_records(250)
        out = compute(records, bbox)
        total = 0
        cursor = None
        while True:
            page = page_blocks(
                records, bbox, pre_state=DRY, post_state=WATER,
                cursor=cursor, limit=100,
            )
            total += len(page["blocks"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        self.assertEqual(total, cell(out, DRY, WATER)["block_count"])
        self.assertEqual(total, 250)

    def test_fingerprint_changes_with_scope_csv_and_exclusions(self):
        records, bbox = many_blocks_records(5)
        base = result_fingerprint(records, bbox)
        self.assertEqual(base, result_fingerprint(records, bbox))
        # 范围
        self.assertNotEqual(base, result_fingerprint(records, (0, 0, 51, 100)))
        # CSV
        changed = {
            "pre": records["pre"],
            "post": records["post"][:-1],
        }
        self.assertNotEqual(base, result_fingerprint(changed, bbox))
        # 排除项
        self.assertNotEqual(
            base, result_fingerprint(records, bbox, {"pre": ["P"], "post": []})
        )


class MemoryBoundTests(unittest.TestCase):
    def test_compute_does_not_materialize_grid(self):
        """汇总不得依赖 nx*ny 的网格对象。

        用 faceted 记录堆出大量切分边，若实现保留整张网格，内存/对象数会
        随 nx*ny 暴涨；这里通过 tracemalloc 峰值粗略约束，并验证正确性。
        """
        import tracemalloc

        # 40 条灾前 + 40 条灾后，交错边界 => 81x81 网格。
        pre = [r(f"P{i}", 5, i, 0, 81 - i, 81, DRY) for i in range(1, 41)]
        post = [r(f"Q{i}", 5, 0, i, 81, 81 - i, WATER) for i in range(1, 41)]
        records = {"pre": pre, "post": post}
        bbox = (0, 0, 81, 81)

        tracemalloc.start()
        out = compute(records, bbox)
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(out["totals"]["grid_cells"], 81 * 81)
        self.assertEqual(
            out["totals"]["bbox_area"],
            sum(c["area"] for row in out["matrix"] for c in row),
        )
        # 网格若被完整物化，仅 6561 个状态元组就远超 1 MiB；流式实现应远低于此。
        self.assertLess(peak, 1_000_000)



class CsvParseTests(unittest.TestCase):
    HEADER = "片号,优先级,xmin,ymin,xmax,ymax,判读结果\n"

    def test_parse_chinese_header(self):
        text = self.HEADER + "A1,5,0,0,10,10,干地\nA2,4,1,1,9,9,积水\n"
        recs = parse_csv(text)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0].frame, "A1")
        self.assertEqual(recs[0].result, DRY)
        self.assertEqual(recs[1].result, WATER)

    def test_parse_english_aliases(self):
        text = ("frame,priority,xmin,ymin,xmax,ymax,result\n"
                "F1,3,0,0,5,5,water\nF2,3,0,0,5,5,Dry\n")
        recs = parse_csv(text)
        self.assertEqual(recs[0].result, WATER)
        self.assertEqual(recs[1].result, DRY)

    def test_bad_integer_and_bad_rect(self):
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,0.5,0,10,10,干地\n")
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,10,10,0,0,干地\n")
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,0,0,10,10,未知\n")

    def test_missing_column(self):
        with self.assertRaises(CSVParseError):
            parse_csv("片号,优先级,xmin,ymin,xmax,ymax\nA,1,0,0,1,1\n")

    def test_max_40_records(self):
        rows = [self.HEADER.strip()]
        for i in range(41):
            rows.append(f"F{i},1,0,0,1,1,干地")
        with self.assertRaises(CSVParseError):
            parse_csv("\n".join(rows) + "\n")

    def test_gbk_encoding_path(self):
        from app.logic import decode_csv_bytes

        text = self.HEADER + "片甲,2,0,0,3,3,积水\n"
        recs = parse_csv(decode_csv_bytes(text.encode("gbk")))
        self.assertEqual(recs[0].frame, "片甲")
        self.assertEqual(recs[0].result, WATER)

    def test_empty_file(self):
        with self.assertRaises(CSVParseError):
            parse_csv("")
        with self.assertRaises(CSVParseError):
            parse_csv("\n\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
