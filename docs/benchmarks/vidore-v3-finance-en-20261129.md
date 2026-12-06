# ViDoRe V3 Finance English (November 29, 2026)

## Overview

On all 309 English queries per format, OAM's native ranked Resource recall led the published Hindsight baseline by **0.609 combined percentage points on Markdown** and **0.526 on PDF**, with an **8,000-token evidence cap**. Caller p95 was **55.9% lower on Markdown** and **25.4% lower on PDF**. Markdown median latency was 31.1% higher and PDF median latency was 9.4% lower.

## 1. Full-cohort results

The corpus contains 2,942 pages from six annual reports. The Markdown input covers 2,923 nonblank OCR pages and 19 blank page slots. Both runs used the original English queries and graded page judgments. The Agent Memory Benchmark (AMB) scorer evaluates the first ten distinct page references. nDCG@10 rewards placing more relevant pages earlier. Recall@10 measures the fraction of judged relevant pages recovered. The combined gap is the difference between the sums of the two unrounded percentages. [Finance English dataset](https://huggingface.co/datasets/vidore/vidore_v3_finance_en) · [Pinned AMB scorer](https://github.com/vectorize-io/agent-memory-benchmark/blob/01bd83f3fa5245d6be3986cfab81fdd828f26acd/src/memory_bench/dataset/knowledge.py)

| Format | Retrieval system | nDCG@10 | Recall@10 | Combined gap | Caller p50 / p95 | Median returned evidence tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Markdown | OAM native, 8k | 72.6051% | 75.6632% | +0.609 pp | 1.874 / 2.205 s | 7,908 |
| Markdown | Hindsight, published | 72.4581% | 75.2017% | Reference | 1.429 / 5.005 s | Unavailable |
| PDF | OAM native, 8k | 74.7672% | 79.0989% | +0.526 pp | 3.872 / 4.631 s | 7,936 |
| PDF | Hindsight, published | 74.7760% | 78.5645% | Reference | 4.275 / 6.206 s | Unavailable |

OAM timing runs from offered arrival to receipt of the complete native response. Hindsight timing comes from the published AMB Knowledge Bank run on the same queries. The timings describe separately operated deployments. The Hindsight archive provides ranked page IDs and timing, so its actual returned evidence token counts are unavailable. [Published Hindsight Markdown results](https://raw.githubusercontent.com/vectorize-io/agent-memory-benchmark/01bd83f3fa5245d6be3986cfab81fdd828f26acd/outputs/vidore-v3-markdown/hindsight-kb/retrieval/finance_en.json.gz) · [Published Hindsight PDF results](https://raw.githubusercontent.com/vectorize-io/agent-memory-benchmark/01bd83f3fa5245d6be3986cfab81fdd828f26acd/outputs/vidore-v3-pdf/hindsight-kb/retrieval/finance_en.json.gz)

## 2. OAM retrieval settings

Both formats use EmbeddingGemma 2 and BM25 to find candidate pages, Jev 1.14.0 to rerank complete indexed page text, and optional Qwen3-VL-Rerank scores when they arrive within the deadline. PDF search uses page images and extracted text. The tested Normal recall sent `include.ranked_pages: true` to `POST /v1/recall`. It returned ordered page references and attached up to 8,000 tokens of evidence after ranking. The evaluated build SHA-256 was `40b89b71ddb2111b525f43f3d97075345508845ba685efc1b0e52833cca4e41f`. Both formats used that build. A matching public OAM commit remains unverified. [OAM recall API reference](https://github.com/rocke2020/open-agent-memory/blob/7ba196927bf765fe9548666050981719596f5dac/docs/api.md#recall)

| Recorded setting | Value |
| --- | --- |
| Entry point | Normal `POST /v1/recall`, `include.ranked_pages: true` |
| Models | `google/embeddinggemma-2`, `jev-1.14.0`, `qwen3-vl-rerank` |
| Limits | Default 8,000 evidence tokens; runtime Normal deadline 16 s |
| Offered arrivals | Markdown every 10 s; PDF every 9 s |
| Index and coverage | Retained indexes; 2,942 page slots, including 19 blank Markdown slots |
| Receipt reuse | 16 development receipts reused and 293 new receipts per format |

The non-development cohort contains the other 293 queries, which earlier experiments also inspected. A fresh rerun requires the evaluated runtime and compatible source indexes. The OAMB report provides an offline scorer for the recorded results. The ranked-page result and attached evidence have separate limits: the scorer reads the first ten distinct page references, while the 8,000-token cap bounds attached evidence. [Dated OAMB report](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/vidore-v3-finance-en-20261129/report.md) · [Run configuration](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/vidore-v3-finance-en-20261129/run-config.json) · [Per-query artifacts](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

The evaluation used existing indexes and 32 matching development receipts. The other 586 recalls completed on their first attempt. Each of the 618 saved results returned at least ten distinct ranked references. The run measured page retrieval, with zero answer or judge calls.

## 3. Cohort breakdown

The full set includes 16 queries per format used during development. On the other 293 queries per format, OAM had lower caller p95 and Hindsight had higher combined accuracy.

| Format | OAM nDCG@10 / Recall@10 | Hindsight nDCG@10 / Recall@10 | Combined gap | OAM p50 / p95 | Hindsight p50 / p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Markdown | 73.3327% / 75.8131% | 74.1310% / 76.7144% | −1.700 pp | 1.879 / 2.204 s | 1.429 / 5.073 s |
| PDF | 75.4935% / 79.6868% | 76.0869% / 79.8001% | −0.707 pp | 3.892 / 4.642 s | 4.256 / 6.161 s |

[Benchmark results](../benchmarks.md)
