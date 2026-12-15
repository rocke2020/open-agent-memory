"""Name and dense candidates share one bounded extraction reference selection."""

import pytest


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ({"text": "I joined NR.", "context": "Old context only."}, "I joined NR."),
        (
            {"center": {"text": "我加入了NR。"}, "previous_context_only": "旧的上下文"},
            "我加入了NR。",
        ),
        (
            {
                "passages": [
                    {"center": {"text": "I joined NR."}},
                    {"center": {"text": "后来我离开了。"}},
                ],
                "previous_context_only": "unowned",
            },
            "I joined NR.\n后来我离开了。",
        ),
    ],
)
def test_name_candidate_query_uses_owned_centers_in_original_order(inputs, expected):
    from oam.indexing.entity_candidates import source_query_text

    assert source_query_text(inputs) == expected


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (1, ["alias-only"]),
        (2, ["alias-only", "dense-first"]),
        (4, ["alias-only", "dense-first", "other-name", "dense-second"]),
    ],
)
def test_alias_candidates_survive_a_full_dense_pool_without_exceeding_reference_cap(
    limit, expected
):
    from oam.indexing.entity_candidates import merge_reference_ids

    names = [
        {"names": [{"memory_id": "alias-only"}]},
        {"names": [{"memory_id": "other-name"}]},
    ]
    assert (
        merge_reference_ids(names, ["dense-first", "dense-second", "dense-third"], limit)
        == expected
    )


def test_same_fact_proposed_by_multiple_entities_uses_one_reference_slot():
    from oam.indexing.entity_candidates import merge_reference_ids

    names = [{"names": [{"memory_id": "shared"}]}] * 2
    assert merge_reference_ids(names, ["shared", "other"], 3) == ["shared", "other"]


def test_disabled_reference_budget_selects_nothing():
    from oam.indexing.entity_candidates import merge_reference_ids

    assert merge_reference_ids([{"names": [{"memory_id": "old"}]}], ["dense"], 0) == []


@pytest.mark.parametrize(
    ("source", "expected", "excluded"),
    [
        ("我姐说她周五坐车。", {"姐", "周五"}, {"她周"}),
        ("姐姐去北京大学。", {"姐姐", "北京大学"}, {"姐", "北京", "大学"}),
        ("张三丰买了水杯。", {"张三丰", "水杯"}, {"张三", "水"}),
        ("甲\n乙，丙。", {"甲", "乙", "丙"}, {"甲乙", "乙丙"}),
        ("阿岚捡到了钥匙。", {"阿岚", "钥匙"}, {"了钥"}),
        ("核对接送时间和客厅地板。", {"接送时间", "客厅地板"}, {"送时间", "客厅地"}),
        ("接送，时间\n客厅 地板", {"接送", "时间", "客厅", "地板"}, {"接送时间", "客厅地板"}),
        ("Nova Research submitted NR.", set(), {"NR", "Nova"}),
    ],
)
def test_han_name_proposals_require_complete_source_boundaries(source, expected, excluded):
    from oam.indexing.entity_candidates import _han_name_keys

    keys = _han_name_keys(source)
    assert len(keys) == len(set(keys))
    assert expected <= set(keys)
    assert excluded.isdisjoint(keys)


def test_index_name_candidates_can_reach_a_late_center_without_changing_recall_terms():
    from oam.indexing.entity_candidates import _han_name_keys
    from oam.retrieval.fts import query_terms

    text = " ".join(f"id{i}" for i in range(80)) + "\n新的主角来了。"
    assert len(query_terms(text).candidates) == 64
    assert ("simple", "主角") not in query_terms(text).candidates
    assert "主角" in _han_name_keys(text)


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("请把展台B12移到窗边。", "展台b12"),
        ("明早从N7线出发。", "n7线"),
        ("从北岸２号楼出发。", "北岸2号楼"),
        ("设备XR5继续使用。", "设备xr5"),
        ("昨天的A股公告。", "a股"),
    ],
)
def test_late_mixed_names_use_complete_tokens_in_the_bounded_name_probe(source, name):
    from oam.indexing.entity_candidates import _han_name_keys
    from oam.retrieval.fts import query_terms

    prefix = " ".join(f"id{i}" for i in range(80))
    text = f"{prefix}\n{source}"
    assert query_terms(text) == query_terms(prefix)
    assert name in _han_name_keys(text)


def test_mixed_name_probe_keeps_word_identifier_and_source_boundaries():
    from oam.indexing.entity_candidates import _han_name_keys

    for text in ("展台B120", "展台B12_X", "展台B12-1", "展台B12.1", "展台 B12", "展台\nB12"):
        assert "展台b12" not in _han_name_keys(text)
    assert "n7线" not in _han_name_keys("XA_N7线")
    assert "北岸2号楼" not in _han_name_keys("从北岸２号楼下车。")
    assert "n7线" not in _han_name_keys("éN7线")
    assert "展台b12" not in _han_name_keys("展台B12\u0301")
    assert "张三" not in _han_name_keys("张三丰搬到Ａ９号楼。")
    assert "n7" not in _han_name_keys("N7线")


def test_whole_names_survive_interleaving_with_repeated_dense_topics():
    from oam.indexing.entity_candidates import merge_reference_ids

    candidates = [
        {"names": [{"memory_id": mid, "whole_han": whole}]}
        for mid, whole in [
            ("substring", False),
            ("alpha", True),
            ("alpha", True),
            ("beta", True),
            ("gamma", True),
        ]
    ]
    dense = ["alpha", "dense", "more"]
    assert merge_reference_ids(candidates, dense, 2) == ["alpha", "beta"]
    assert merge_reference_ids(candidates, dense, 5) == [
        "alpha",
        "beta",
        "gamma",
        "substring",
        "dense",
    ]
    assert merge_reference_ids([], dense, 2) == ["alpha", "dense"]


@pytest.mark.parametrize(
    ("sentence", "complete"),
    [
        ("顾彦青准备去打网球。", "顾彦青"),
        ("我从小就住在天宁路实验小学附近。", "天宁路实验小学"),
        ("北岸修复技术研究中心明天开放。", "北岸修复技术研究中心"),
    ],
)
def test_late_multiword_han_names_reach_extraction_without_extending_recall(sentence, complete):
    from oam.indexing.entity_candidates import _han_name_keys
    from oam.retrieval.fts import query_terms

    prefix = " ".join(f"id{i}" for i in range(80))
    text = f"{prefix}\n{sentence}"
    assert query_terms(text) == query_terms(prefix)
    assert complete in _han_name_keys(text)


def test_multiword_han_proposals_do_not_cross_breaks_or_cut_a_word():
    from oam.indexing.entity_candidates import _han_name_keys

    for separator in (" ", "。", "\n", "2", "A"):
        keys = _han_name_keys(f"北岸修复{separator}技术研究中心今天开放。")
        assert "北岸修复技术研究中心" not in keys
    assert "张三" not in _han_name_keys("张三丰下山。")
    assert len(_han_name_keys(" ".join(["我"] * 256))) == 1


def test_han_name_window_slides_without_unbounded_span_enumeration():
    from oam.indexing.entity_candidates import _han_name_keys

    keys = _han_name_keys("城市北岸修复技术研究中心")
    assert "城市北岸修复技术研究" in keys
    assert "北岸修复技术研究中心" in keys
    assert "城市北岸修复技术研究中心" not in keys


def test_repeated_support_cannot_crowd_out_a_distinct_eligible_namesake():
    from oam.indexing.references import _prioritize_name_coverage

    def support(mid, *ids):
        return {"id": mid, "entities": [{"name": "王林", "name_id": key} for key in ids]}

    first = support("first", "a", "b")
    same = support("repeat", "a")
    other = support("different", "c")
    rows = [first, same, other]
    assert _prioritize_name_coverage(rows, {"a", "b", "c"}, 2) == [first, other]
    assert _prioritize_name_coverage(rows, {"a", "b"}, 2) == [first, same]
    assert _prioritize_name_coverage(rows, {"a", "b", "c"}, 0) == []
    assert _prioritize_name_coverage(rows, {"a", "b", "c"}, 3) == rows
    assert _prioritize_name_coverage([first, same, {"id": "lost"}], {"a", "c"}, 2) == [first, same]
    assert _prioritize_name_coverage([first, same, same, other], {"a", "b", "c"}, 3) == [
        first,
        other,
        same,
    ]


def test_support_order_is_stable_if_extra_names_cannot_fit_the_limit():
    from oam.indexing.references import _prioritize_name_coverage

    rows = [{"id": i, "entities": [{"name_id": name}]} for i, name in enumerate("abc")]
    assert _prioritize_name_coverage(rows, set("abc"), 2) == rows[:2]


def test_multi_name_support_improves_whole_id_coverage_without_displacing_other_ids():
    from copy import deepcopy

    from oam.indexing.references import _prioritize_name_coverage

    def chosen(*groups):
        rows = [
            {"id": i, "entities": [{"name_id": k, "name": "王林"} for k in keys]}
            for i, keys in enumerate(groups)
        ]
        original = deepcopy(rows)
        selected = _prioritize_name_coverage(rows, set("abcdef"), 2)
        assert rows == original
        return [r["id"] for r in selected]

    assert chosen("a", "b", "ac") == [1, 2]
    assert chosen("a", "b", "ac", "ac") == [1, 2]
    assert chosen("a", "b", "abc", "d") == [2, 3]
    assert chosen("a", "b", "cd", "ef") == [0, 1]
    assert chosen("a", "a", "b", "acd", "ef") == [0, 2]
    assert chosen("a", "b", "abxy") == [0, 1]
    assert chosen("", "", "xyz") == [0, 1]


def test_delimited_han_names_keep_the_full_spelling_beyond_the_term_limit():
    from oam.indexing.entity_candidates import _delimited_han_keys
    from oam.retrieval.fts import query_terms

    prefix = " ".join(f"id{i}" for i in range(80))
    text = prefix + "\n看了《沿江 Nova 3.2：从“岸”到桥》、〈我〉、「山河」和『春日』。"
    assert query_terms(text) == query_terms(prefix)
    assert _delimited_han_keys(text, 1024) == [
        "“岸”",
        "《沿江 nova 3.2:从“岸”到桥》",
        "〈我〉",
        "「山河」",
        "『春日』",
    ]


def test_delimited_candidates_respect_passages_pairs_and_byte_limit():
    from oam.indexing.entity_candidates import _delimited_han_keys

    text = "《北\n岸》〈风》“ABC”《张三丰》《我》《我》"
    assert _delimited_han_keys(text, 9) == ["《我》"]
    assert _delimited_han_keys(text, 8) == []
    assert _delimited_han_keys(text, 1024) == ["《张三丰》", "《我》"]


def test_same_name_witness_prefers_user_and_latest_mention_before_stable_id():
    from unittest.mock import MagicMock

    from oam.config import load_config
    from oam.indexing.entity_candidates import eligible_entity_name_candidates
    from oam.paths import default_config_path

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = []
    cfg = load_config(default_config_path()).config
    for text in ("小林把昨天修好的车送回去了。", "The store reopened this morning."):
        assert (
            eligible_entity_name_candidates(
                connection, cfg, generation_id="g", text=text, excluded_source_id="now"
            )
            == []
        )
        sql, args = cursor.execute.call_args.args
        assert "(s.locator->>'role'='user') DESC NULLS LAST," in sql
        assert "w.mentioned_at DESC NULLS LAST,s.support_id LIMIT 1" in sql
        assert "(w.tenant_id,w.user_id,w.memory_id,w.generation_id)=" in sql
        assert "(s.tenant_id,s.user_id,s.memory_id,s.generation_id)" in sql
        assert "w.kind='fact'" in sql
        assert args["entities"] == cfg.index.entity_resolution_candidates
