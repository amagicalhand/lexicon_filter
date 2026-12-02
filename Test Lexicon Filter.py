#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lexicon_filter as lf


class TestLexiconFilter(unittest.TestCase):
    def test_tokenizer_emoji_no_infinite_swallow(self):
        tok = lf.Tokenizer()
        tokens = tok.tokenize("我真的爱女👊，太离谱了女👊")
        self.assertIn("女👊", tokens)
        self.assertNotIn("爱女👊", tokens)

    def test_embedding_single_char_not_high(self):
        emb = lf.Embedding(["女👊", "理中客"])
        self.assertEqual(emb.score("女"), 0.0)
        self.assertEqual(emb.score("理"), 0.0)
        self.assertEqual(emb.score("赛博藤壶"), 0.0)
        emb2 = lf.Embedding(["藤壶"])
        self.assertEqual(emb2.score("赛博藤壶"), 1.0)

    def test_fetcher_json_dict_list_extracts_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "comments.json"
            p.write_text(json.dumps([
                {"content": "黑神话好好玩", "uid": 123},
                {"message": "打游戏真开心"},
            ], ensure_ascii=False), encoding="utf-8")
            comments = lf.CommentFetcher._from_file({"comment_file": str(p)})
            self.assertEqual(comments, ["黑神话好好玩", "打游戏真开心"])

    def test_antagonism_no_false_positive_on_daily_words(self):
        scorer = lf.Scorer(lf.Config.SEED_TERMS)
        _, has_antag = scorer._comment_evidence("黑神话打游戏观众朋友们改一下", {"理中客"})
        self.assertFalse(has_antag)

    def test_intensity_no_dilution_by_low_weight_term(self):
        scorer = lf.Scorer(lf.Config.SEED_TERMS)
        comments = ["藤壶和理中客", "普通评论一", "普通评论二", "普通评论三", "普通评论四"]
        score_both, _, _ = scorer.intensity({"藤壶": 1, "理中客": 1}, comments, engaged=False)
        score_only_low, _, _ = scorer.intensity({"理中客": 1}, comments, engaged=False)
        self.assertGreater(score_both, score_only_low)

    def test_interaction_anomaly_continuous_caution_and_skip(self):
        scorer = lf.Scorer(lf.Config.SEED_TERMS)
        a_caution, _ = scorer.interaction_anomaly({"view": 1000, "like": 100, "reply": 50})
        self.assertGreaterEqual(a_caution, lf.Config.INTERACT_ANOMALY_CAUTION)
        self.assertLess(a_caution, lf.Config.INTERACT_ANOMALY_SKIP)

        a_skip, _ = scorer.interaction_anomaly({"view": 1000, "like": 100, "reply": 100})
        self.assertGreaterEqual(a_skip, lf.Config.INTERACT_ANOMALY_SKIP)

    def test_cooccur_with_seed_accurate(self):
        fetcher = lf.CommentFetcher()
        tok = lf.Tokenizer()
        scorer = lf.Scorer(lf.Config.SEED_TERMS, tokenizer=tok)
        comments = [
            "藤壶又在搞事情",
            "藤壶搞事情没完没了",
            "理中客路过",
        ]
        res = lf.process_video({"bvid": "bv1", "view": 10000, "like": 500, "reply": 10}, comments, fetcher, scorer, tok)
        by_term = {c.term: c.with_seed for c in res.cooccur}
        if "搞事情" in by_term:
            self.assertEqual(by_term["搞事情"], "藤壶")

    def test_demo_pipeline_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = lf.run_pipeline(
                demo=True,
                out_json=str(Path(tmp) / "r.json"),
                out_csv=str(Path(tmp) / "r.csv"),
            )
            decisions = {r.bvid: r.decision for r in out["results"]}
            self.assertEqual(decisions["demo_003_commentary"], "SKIP")
            self.assertEqual(decisions["demo_001_tech_review"], "ALLOW")


if __name__ == "__main__":
    unittest.main()