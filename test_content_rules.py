"""成稿选题排除规则。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import build_brief
import write_brief
from content_validation import excluded_leader_news


class LeaderNewsTests(unittest.TestCase):
    def test_variants(self):
        for title in ("国家主席习", "习主席", "习抵迈阿密", "习近平", "習近平", "习总书记",
                      "China’s Xi", "Xi Jinping", "President Xi", "习[[c:主席]]"):
            self.assertTrue(excluded_leader_news(title), title)
        for title in ("机器学习与算力", "实习生", "消费习惯", "美联储主席", "G20财长会议",
                      "Xiaomi", {"sources": [{"title": "习近平"}]}):
            self.assertFalse(excluded_leader_news(title), title)

    def test_pool_filters_full_summary_and_supplement(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(write_brief, "BASE", Path(tmp)):
            end = write_brief.parse_iso("2026-12-14T08:20:01+08:00")
            item = dict(published_at=end.isoformat(), source_id="official", verified=True,
                        url="https://example.com/news", title="亚洲原油折价扩大")
            for feed, items in (
                ("news_feed", [item, dict(item, title="峰会", summary="文" * 1600 + "习近平")]),
                ("supplemental_news", [dict(item, title="Xi Jinping arrives")]),
            ):
                Path(tmp, feed + ".json").write_text(json.dumps({"items": items}))
            pool = write_brief.build_news_pool(end, end)
            self.assertEqual([n["title"] for n in pool], [item["title"]])

    def test_final_render_blocks_split_name(self):
        with self.assertRaisesRegex(SystemExit, "整条撤换"):
            build_brief.validate_final_render(
                {"date_yyyymmdd": "20261214", "date_cn": "2026年12月14日（周一）"},
                "<span>习</span>主席出席峰会")

    def test_build_rejects_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "content_20260927.json"
            data = json.dumps({"alert": "习近平", "sections": []})
            path.write_text(data)
            with mock.patch("sys.argv", ["build_brief.py", str(path)]):
                with self.assertRaisesRegex(SystemExit, "整条撤换"):
                    build_brief.main()
            self.assertEqual(path.read_text(), data)


class ReaderFontSizeTests(unittest.TestCase):
    """正文可读性：段落 16px，逻辑快读/表格/导读不低于 15px。"""

    def test_bullet_and_note_sizes(self):
        self.assertIn("font-size:16px", build_brief.bullet("测试正文。", "#000000"))
        self.assertIn("font-size:15px", build_brief.note_bar("测试。", "red", "#000000"))

    def test_tables_not_below_15px(self):
        row = {"price": "1", "chg": "+1%", "dir": "up"}
        html = build_brief.render_index_table("标签", [row] * len(build_brief.INDEX_NAMES))
        self.assertIn("font-size:15px", html)
        cal = build_brief.render_calendar(
            [{"date": "10月12日 周一", "event": "20:30 事件", "stars": 3}])
        self.assertIn("font-size:15px", cal)

    def test_calendar_weekday_on_second_line(self):
        cal = build_brief.render_calendar(
            [{"date": "10月12日 周一", "event": "20:30 事件", "stars": 3}])
        self.assertIn("10月12日<br>周一", cal)


if __name__ == "__main__":
    unittest.main()
