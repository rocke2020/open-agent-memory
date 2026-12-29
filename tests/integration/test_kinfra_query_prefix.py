"""Paired KinFRA cosine rankings with fixed, unprefixed passages."""

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import yaml

from oam.config import OAMConfig
from oam.models.embedding_text import GEMMA_SEARCH_PREFIX
from oam.models.runtime import ModelOutputError, RuntimeModels
from oam.paths import config_defaults_path

# Each raw passage has one short query and one paraphrase.
CASES = [
    ("每日科技摘要：新款国产芯片发布，研究团队展示了新一代机器人。", "科技", "有哪些硬件创新？"),
    ("周末北部山区将出现强降雨，气象台提醒游客注意山洪。", "天气", "周六爬山要带伞吗？"),
    (
        "机场线末班列车延长运营到凌晨一点，可在东站换乘二号线。",
        "地铁",
        "深夜从机场还能坐轨道交通吗？",
    ),
    (
        "出差报销要提交含公司税号的电子增值税票据和付款凭证。",
        "发票",
        "财务需要什么凭证才能报销差旅费？",
    ),
    ("手冲时把豆子磨成中等粗细，用九十二度的水分三次注入滤杯。", "咖啡", "冲煮时水温应该是多少？"),
    (
        "市立分馆的纸质书可在线续借一次，逾期后需要到服务台办理。",
        "图书馆",
        "借来的书到期了还能续吗？",
    ),
    (
        "手机长时间闲置时建议保留一半电量，避免在高温环境下充电。",
        "电池",
        "旧手机收起来之前要充满吗？",
    ),
    ("产品组的周例会改在周三上午，参会人员请提前阅读议程。", "会议", "团队这周什么时候开会？"),
]
DISTRACTORS = ["我到了。", "小林", "下次我来。", "科技馆周一闭馆，周二恢复售票。"]


def compare(client, url, key, cases, distractors):
    env = {
        "OAM_EMBEDDING_URL": url,
        "OAM_EMBEDDING_KEY": key,
        "OAM_EMBEDDING_MODEL": "kinfra-vl-embedding-2b",
    }
    defaults = yaml.safe_load(config_defaults_path().read_text(encoding="utf-8"))
    defaults["models"]["embedding"]["protocol"] = "kinfra_multimodal"
    defaults["index"]["embedding_dimensions"] = 2048
    config = OAMConfig.model_validate(defaults)
    models = RuntimeModels(config, env, client)
    passages = [case[0] for case in cases] + distractors
    queries = [(i, q) for i, (_, *questions) in enumerate(cases) for q in questions]
    texts = list(
        dict.fromkeys(passages + [t for _, q in queries for t in (q, GEMMA_SEARCH_PREFIX + q)])
    )

    usage = []

    def encode(text):
        try:
            result = models.embed((text,), timeout_seconds=30, preserve_input=True)
        except Exception as exc:
            usage.append(getattr(getattr(exc, "usage", None), "total_tokens", None))
            raise
        usage.append(result.usage.total_tokens)
        return result

    # This protocol fuses multiple blocks into one vector. Send one request per text.
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = dict(zip(texts, pool.map(encode, texts), strict=True))
    finally:
        print(
            f"calls={len(usage)} tokens={sum(n for n in usage if n is not None)} "
            f"unknown={usage.count(None)}"
        )
    vectors = {}
    for text, result in results.items():
        vector = result.vectors[0]
        norm = math.hypot(*vector)
        vectors[text] = tuple(value / norm for value in vector)
    rows = []
    for target, query in queries:
        pair = (query, GEMMA_SEARCH_PREFIX + query)
        assert vectors[pair[0]] != vectors[pair[1]]
        ranks = []
        for text in pair:
            scores = [math.sumprod(vectors[text], vectors[p]) for p in passages]
            score = scores.pop(target)
            ranks.append(1 + sum(other >= score for other in scores))
            print(f"{text} rank={ranks[-1]} score={score:.5f} margin={score - max(scores):+.5f}")
        rows.append((query, *ranks))
    return rows


def test_prefix_changes_only_queries_and_ranking_uses_cosine(tmp_path, monkeypatch):
    # A literal deployment model must not redirect a paid comparison.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/oam.yaml").write_text(
        "models:\n  embedding:\n    model: another-model\n    model_env: null\n"
    )
    vectors = {
        "目标": [1, 0],
        "其他": [6, 8],
        "科技": [0, 1],
        "task: search result | query: 科技": [3, 0],
    }
    sent = []

    def respond(request):
        assert request.url.path == "/v1/embeddings/multimodal"
        body = json.loads(request.content)
        assert body["model"] == "kinfra-vl-embedding-2b"
        (block,) = body["input"]
        sent.append(block["text"])
        vector = vectors[block["text"]] + [0] * 2046
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": vector}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows = compare(
            client, "https://example.invalid/v1", "fixture", [("目标", "科技")], ["其他"]
        )
    assert sorted(sent) == sorted(vectors)
    assert rows == [("科技", 2, 1)]


def test_provider_error_preserves_usage_before_failing(capsys):
    def respond(request):
        text = json.loads(request.content)["input"][0]["text"]
        invalid = text == "task: search result | query: 科技"
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [] if invalid else [1] * 2048}],
                "usage": {
                    "prompt_tokens": 9 if invalid else 3,
                    "total_tokens": 9 if invalid else 3,
                },
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(ModelOutputError, match="dimension"),
    ):
        compare(client, "https://example.invalid/v1", "fixture", [("目标", "科技")], ["其他"])
    assert "calls=4 tokens=18 unknown=0" in capsys.readouterr().out


@pytest.mark.live
@pytest.mark.skipif(os.getenv("OAM_TEST_LIVE_KINFRA") != "1", reason="opt-in KinFRA requests")
def test_live_kinfra_query_prefix():
    with httpx.Client(trust_env=False) as client:
        rows = compare(
            client,
            os.environ["OAM_EMBEDDING_URL"],
            os.environ["OAM_EMBEDDING_KEY"],
            CASES,
            DISTRACTORS,
        )
    for column, label in enumerate(("raw", "prefixed"), start=1):
        ranks = [row[column] for row in rows]
        print(
            f"{label} top1={ranks.count(1)}/{len(ranks)} "
            f"top3={sum(rank <= 3 for rank in ranks)}/{len(ranks)}"
        )
