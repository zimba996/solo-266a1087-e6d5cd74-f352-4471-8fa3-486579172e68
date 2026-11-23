"""Flask 端到端测试：上传、失败保留结果、排除影像联动。"""

import io
import json
import sys
import unittest

sys.path.insert(0, ".")

from app.app import app  # noqa: E402

HEADER = "片号,优先级,xmin,ymin,xmax,ymax,判读结果\n"
PRE_CSV = HEADER + "PA,5,0,0,100,100,干地\n"
POST_CSV = (
    HEADER
    + "QA,5,0,0,60,100,干地\n"
    + "QB,5,60,0,100,100,积水\n"
)


class AppFlowTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()

    def _post_csv(self, period, content):
        data = {"file": (io.BytesIO(content.encode("utf-8")), f"{period}.csv")}
        return self.client.post(
            f"/api/upload/{period}", data=data, content_type="multipart/form-data"
        )

    def test_full_flow_and_matrix(self):
        resp = self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ok"], True)

        r1 = self._post_csv("pre", PRE_CSV)
        self.assertEqual(r1.status_code, 200)
        r2 = self._post_csv("post", POST_CSV)
        self.assertEqual(r2.status_code, 200)

        state = self.client.get("/api/state").get_json()
        result = state["result"]
        self.assertIsNotNone(result)
        # 灾前全干地；灾后西 60% 干、东 40% 积水
        self.assertEqual(result["matrix"][1][0]["area"], 4000)  # 干地->积水
        self.assertEqual(result["matrix"][1][1]["area"], 6000)  # 干地->干地
        self.assertTrue(result["matrix"][1][0]["is_new_water"])

    def test_failed_upload_keeps_current_result(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", PRE_CSV)
        self._post_csv("post", POST_CSV)
        before = self.client.get("/api/state").get_json()["result"]
        self.assertEqual(before["matrix"][1][0]["area"], 4000)

        # 损坏的灾后 CSV：应失败且不动状态
        bad = self._post_csv("post", "片号,优先级\n只有,两列\n")
        self.assertEqual(bad.status_code, 400)
        payload = bad.get_json()
        self.assertFalse(payload["ok"])
        self.assertIn("当前结果已保留", payload["error"])

        after = self.client.get("/api/state").get_json()
        self.assertEqual(after["filenames"]["post"], "post.csv")
        self.assertEqual(after["result"]["matrix"][1][0]["area"], 4000)

        # 未带文件同样保留
        no_file = self.client.post("/api/upload/pre", data={})
        self.assertEqual(no_file.status_code, 400)
        still = self.client.get("/api/state").get_json()
        self.assertTrue(still["uploaded"]["pre"])

    def test_exclusion_updates_area_and_detail(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        # 灾前：低优先级积水全覆盖 + 高优先级干地全覆盖
        pre = (
            HEADER
            + "LOW,1,0,0,100,100,积水\n"
            + "HIGH,5,0,0,100,100,干地\n"
        )
        self._post_csv("pre", pre)
        self._post_csv("post", "".join([HEADER, "P,5,0,0,100,100,积水\n"]))

        state = self.client.get("/api/state").get_json()
        # 高优先级干地生效：干地->积水 10000
        self.assertEqual(state["result"]["matrix"][1][0]["area"], 10000)

        resp = self.client.post("/api/exclusions", json={"pre": ["HIGH"], "post": []})
        self.assertEqual(resp.status_code, 200)
        updated = resp.get_json()["state"]["result"]
        # HIGH 被排除：LOW 积水生效 -> 积水->积水 10000；干地->积水归零
        self.assertEqual(updated["matrix"][0][0]["area"], 10000)
        self.assertEqual(updated["matrix"][1][0]["area"], 0)
        fp = updated["fingerprint"]
        detail = self.client.get(
            "/api/detail", query_string={"pre": 1, "post": 1, "fingerprint": fp}
        ).get_json()
        blocks = detail["blocks"]
        self.assertTrue(all(b["pre_frames"] == ["LOW"] for b in blocks))
        self.assertEqual(updated["periods"]["pre"]["excluded_frames"], ["HIGH"])

        # 排除不存在的片号 -> 400
        bad = self.client.post("/api/exclusions", json={"pre": ["GHOST"], "post": []})
        self.assertEqual(bad.status_code, 400)

        # 恢复勾选（清空排除）
        back = self.client.post("/api/exclusions", json={"pre": [], "post": []})
        self.assertEqual(back.get_json()["state"]["result"]["matrix"][1][0]["area"], 10000)

    def test_result_has_no_inline_detail_blocks(self):
        self._prepare_basic()
        result = self.client.get("/api/state").get_json()["result"]
        self.assertNotIn("blocks_by_cell", result)
        self.assertIn("fingerprint", result)
        cell = result["matrix"][1][0]  # 干地 -> 积水
        self.assertEqual(cell["area"], 4000)
        self.assertEqual(cell["block_count"], 1)

    def test_detail_paging_and_next_batch(self):
        self._prepare_basic()
        result = self.client.get("/api/state").get_json()["result"]
        fp = result["fingerprint"]
        first = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": fp,
        }).get_json()
        self.assertEqual(first["ok"], True)
        self.assertEqual(first["returned"], 1)
        self.assertIsNone(first["next_cursor"])
        self.assertEqual(first["blocks"][0]["post_frames"], ["QB"])
        self.assertEqual(first["blocks"][0]["pre_frames"], ["PA"])

    def test_detail_rejects_stale_fingerprint(self):
        self._prepare_basic()
        stale = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": "stale-token",
        })
        self.assertEqual(stale.status_code, 409)
        payload = stale.get_json()
        self.assertTrue(payload["stale"])
        self.assertIn("重新打开该格", payload["error"])

    def test_detail_rejected_after_exclusion_change(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", PRE_CSV)
        self._post_csv("post", POST_CSV)
        fp = self.client.get("/api/state").get_json()["result"]["fingerprint"]
        ok = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": fp,
        })
        self.assertEqual(ok.status_code, 200)

        # 排除项变化后旧指纹必须失效
        self.client.post("/api/exclusions", json={"pre": [], "post": ["QB"]})
        stale = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": fp,
        })
        self.assertEqual(stale.status_code, 409)

    def test_failed_upload_keeps_detail_paging(self):
        self._prepare_basic()
        fp = self.client.get("/api/state").get_json()["result"]["fingerprint"]
        first = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": fp,
        }).get_json()

        bad = self._post_csv("post", "片号,优先级\n坏,数据\n")
        self.assertEqual(bad.status_code, 400)

        # 上传失败后同一指纹仍可取后续批次（此处仅一页，验证仍 200）
        again = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": first["fingerprint"],
        })
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["blocks"], first["blocks"])

    def test_detail_paging_over_100_blocks(self):
        # 40 条嵌套方块（每期上限内）产生上千个 DIFFERENT 键的区块，
        # 干地->积水格需要多批才能读完。
        result = self._prepare_nested()
        fp = result["fingerprint"]
        expected_count = result["matrix"][1][0]["block_count"]
        self.assertGreater(expected_count, 100)

        collected = []
        cursor = None
        batches = 0
        while True:
            qs = {"pre": 2, "post": 1, "fingerprint": fp, "limit": 100}
            if cursor is not None:
                qs["cursor"] = json.dumps(cursor)
            page = self.client.get("/api/detail", query_string=qs).get_json()
            self.assertEqual(page["ok"], True)
            self.assertLessEqual(page["returned"], 100)
            collected.extend(page["blocks"])
            batches += 1
            self.assertLess(batches, 1000)
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            self.assertIsNotNone(cursor)
        self.assertEqual(len(collected), expected_count)
        self.assertEqual(batches, (expected_count + 99) // 100)
        areas = sum(b["area"] for b in collected)
        self.assertEqual(areas, result["matrix"][1][0]["area"])

    def test_detail_limit_cannot_exceed_100(self):
        result = self._prepare_nested()
        fp = result["fingerprint"]
        page = self.client.get("/api/detail", query_string={
            "pre": 2, "post": 1, "fingerprint": fp, "limit": 99999,
        }).get_json()
        self.assertEqual(page["returned"], 100)
        self.assertTrue(page["has_more"])

    def _prepare_nested(self):
        header = "片号,优先级,xmin,ymin,xmax,ymax,判读结果\n"
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", header + "P,5,0,0,100,100,干地\n")
        post_rows = "".join(
            f"Q{i},5,{i},{i},{100 - i},{100 - i},积水\n" for i in range(1, 40)
        )
        self._post_csv("post", header + post_rows)
        return self.client.get("/api/state").get_json()["result"]

    def test_detail_requires_ready_result(self):
        resp = self.client.get("/api/detail", query_string={"pre": 1, "post": 1})
        self.assertEqual(resp.status_code, 409)

    def _prepare_basic(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", PRE_CSV)
        self._post_csv("post", POST_CSV)

    def test_bbox_validation_preserves_old_bbox(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        bad = self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": "abc", "ymax": 100,
        })
        self.assertEqual(bad.status_code, 400)
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["bbox"], [0, 0, 100, 100])

    def test_sample_download_and_index(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        sample = self.client.get("/api/sample/pre")
        self.assertEqual(sample.status_code, 200)
        self.assertIn("text/csv", sample.headers["Content-Type"])
        self.assertIn("片号", sample.data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
