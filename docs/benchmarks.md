# Open Agent Memory evaluation results

[Documentation](README.md) · [简体中文](zh/benchmarks.md)

## Overview

Each benchmark report records the measured results, configuration used, and available evidence for offline recomputation.

| Benchmark | OAM result | Report |
| --- | --- | --- |
| LongMemEval S | **476/500 (95.2%)** with an 8,000-token context cap | [November 22 evaluation](benchmarks/lme500-20261122.md) |
| Chat Memory Benchmark 1.0 (Chinese) | **663/714 (92.86%)** originally, **667/714 (93.42%)** with targeted rechecks | [December 18 report with OpenViking and Hindsight results](benchmarks/chat-memory-20261218.md) |
| BEAM-10M | Normal **84.49% mean rubric credit (178/200 passes)** at 12,000 tokens. Experimental evaluator-assisted recovery **85.24% (179/200)** | [November 27 evaluation](benchmarks/beam10m-20261127.md) |
| LegalBench-RAG mini | **88.45% character Recall@5** across 776 queries | [November 25 evaluation](benchmarks/legalbench-ragmini-20261125.md) |
| ViDoRe V3 Finance English | **72.61% / 75.66%** nDCG@10 / Recall@10 for Markdown and **74.77% / 79.10%** for PDF | [November 29 evaluation](benchmarks/vidore-v3-finance-en-20261129.md) |

For choosing a local embedding model, see the same-runtime BF16 text comparison of EmbeddingGemma 2 and Qwen3-Embedding-0.6B. It covers English, Simplified Chinese and cross-language retrieval. [Embedding model comparison](benchmarks/gemma-2-qwen3-embedding-bf16.md)

## 1. LongMemEval S at 8k and 18k

<a id="1-latest-longmemeval-s-476500-at-18k"></a>
<a id="answer-and-judge-variability"></a>

The LongMemEval S report includes the [8k and 18k results](benchmarks/lme500-20261122.md), [November 17 archive and follow-up](benchmarks/lme500-20261122.md#3-november-17-normal-fts-archive-and-follow-up), and [answer and judge variability example](benchmarks/lme500-20261122.md#answer-and-judge-variability).

## 2. Earlier same-context answer-model comparison

See the [466/500 and 463/500 same-context comparison](benchmarks/lme500-20261122.md#6-earlier-same-context-answer-model-comparison).

## 3. BEAM-10M

<a id="beam-10m-matched-replay"></a>
<a id="november-19-beam-10m"></a>
<a id="november-19-oam-and-hindsight-comparison"></a>

The BEAM-10M report includes the [November 27 result](benchmarks/beam10m-20261127.md), [matched Past.dev replay](benchmarks/beam10m-20261127.md#beam-10m-matched-replay), and [November 19 Hindsight comparison](benchmarks/beam10m-20261127.md#november-19-beam-10m).

<a id="legalbench-rag-mini"></a>

## 4. LegalBench-RAG mini

See the [November 25 evaluation and document retrieval configuration](benchmarks/legalbench-ragmini-20261125.md).

## 5. Inspect and recompute the saved results

The [OAMB results index](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/README.md) links the configuration and available evidence for the final run of each dataset. The standalone pages describe what can be recomputed from saved files and what requires the original runtime or index. For a new run, record the exact OAM commit or source build and the effective configuration in OAMB. If indexing and recall used different builds, record both. Record the OAMB runner, dataset, prompts, and scorer revisions independently.

From an OAMB checkout, run the saved-evidence tests for results archived there. The Chinese conversation report documents a separate evaluation and its targeted rechecks.

```bash
git clone https://github.com/rocke2020/open-agent-memory-benchmark.git
cd open-agent-memory-benchmark
uv sync --locked
uv run --locked pytest -q tests/test_public_eval_results.py tests/reporting/test_benchmark_reproduction.py
```
