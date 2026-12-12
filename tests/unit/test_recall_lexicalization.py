from oam.retrieval.fts import IndexStreams, index_streams, query_terms


def test_lexical_representation_keeps_chinese_words_and_mixed_boundaries():
    assert index_streams("APPLE苹果 tree_2026") == IndexStreams("apple tree", "苹果 2026")
    assert index_streams("No 2026苹果") == IndexStreams("no", "no 2026 苹果")
    assert index_streams("Café苹果") == IndexStreams("café", "苹果")


def test_kana_and_hangul_pairs_keep_boundaries_and_frequency():
    text = "ＯＡＭ ｶﾀｶﾅ、うどん/ラーメン 서울역에서 하하하 봄"
    assert index_streams(text) == IndexStreams(
        "oam", "カタ タカ カナ うど どん ラー ーメ メン 서울 울역 역에 에서 하하 하하 봄"
    )
    terms = query_terms(text)
    assert terms.candidates == terms.primary
    assert terms.candidates == (("english", "oam"),) + tuple(
        ("simple", x)
        for x in [
            "カタ",
            "タカ",
            "カナ",
            "うど",
            "どん",
            "ラー",
            "ーメ",
            "メン",
            "서울",
            "울역",
            "역에",
            "에서",
            "하하",
            "봄",
        ]
    )


def test_japanese_retains_han_only_queries_without_double_counting_or_requiring_expansions():
    assert index_streams("東京駅で").simple == "東京 京駅 駅で 東 京 駅"
    terms = query_terms("東京駅で")
    assert terms.primary == (("simple", "東京"), ("simple", "京駅"), ("simple", "駅で"))
    assert set(query_terms("東京駅").candidates) <= set(terms.candidates)
    assert index_streams("北京で").simple == "北京 京で"
    assert query_terms("いろは 서울역", prioritized_names=["서울역"], max_terms=2).candidates == (
        ("simple", "서울"),
        ("simple", "울역"),
    )


def test_query_uses_chinese_content_and_keeps_standalone_modifiers_out_of_or_candidates():
    terms = query_terms("我不喜欢苹果, no peanuts before 2026")
    assert terms.candidates == (
        ("simple", "喜欢"),
        ("simple", "苹果"),
        ("english", "peanuts"),
        ("simple", "2026"),
    )
    assert terms.primary == (
        ("simple", "喜欢"),
        ("simple", "苹果"),
        ("english", "peanuts"),
        ("simple", "2026"),
    )
    assert terms.modifiers == (("simple", "不"), ("simple", "no"), ("simple", "before"))
    assert query_terms("的 不").candidates == ()
