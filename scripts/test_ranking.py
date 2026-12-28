"""Ranking rules that a refactor must not lose. python -m scripts.test_ranking"""
import sqlite3

from app import rank, search


def test_weights_line_up_with_the_columns():
    """bm25() counts UNINDEXED columns. A vector that is one short shifts every weight silently."""
    c = sqlite3.connect(":memory:")
    c.execute("CREATE VIRTUAL TABLE e USING fts5(key UNINDEXED, display_name, description, rep_queries, tags, capabilities, tool_text)")
    c.execute("CREATE VIRTUAL TABLE t USING fts5(tool_id UNINDEXED, entry_key UNINDEXED, name, title, description)")
    for table, w in (("e", rank.FTS_WEIGHTS), ("t", rank.TOOL_FTS_WEIGHTS)):
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
        assert len(w) == len(cols), (table, len(w), cols)
    assert rank.FTS_WEIGHTS[0] == 0 and rank.TOOL_FTS_WEIGHTS[:2] == (0, 0)


def test_a_tool_named_for_the_job_beats_one_that_mentions_it():
    terms = rank.request_terms("charge a credit card")
    named = {"matchedTool": {"name": "charge_card"}}
    mentions = {"matchedTool": {"name": "topup_account"}}
    assert rank.fit_boost(terms, named) > rank.fit_boost(terms, mentions) == 1.0
    assert rank.share_of(rank.request_terms("send emails"), "sendEmail") == 1.0
    order = search._fit_scores({"a": 1 / 61, "b": 1 / 62}, {"a": mentions, "b": named}, "charge a credit card")
    assert order["b"] == 100 > order["a"]


def test_an_additive_candidate_gets_no_boost():
    e = {"matchedTool": {"name": "send_sms"}}
    s = search._fit_scores({"ours": 1 / 61, "theirs": 0.5 / 61}, {"ours": {}, "theirs": e}, "send sms", {"ours"})
    assert s["ours"] == 100 > s["theirs"]


def test_a_request_of_filler_words_still_ranks():
    s = search._fit_scores({"a": 1 / 61, "b": 1 / 62}, {"a": {}, "b": {}}, "the of and")
    assert s["a"] > 0 and s["b"] > 0


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("ok", n)
