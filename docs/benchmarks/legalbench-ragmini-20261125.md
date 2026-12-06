# LegalBench-RAG mini (November 25, 2026)

## Overview

OAM reached **88.45% character Recall@5** on all **776 queries** over **714 documents**, compared with Hindsight's published **87.22%**. The November 25 UTC run measured retrieval directly and made zero answer or judge calls.

## 1. Results

LegalBench-RAG mini measures retrieval from legal documents. OAM and Hindsight searched the same **714 plain-text contracts and policies** under neutral document IDs and scored all **776 queries** with the pinned Agent Memory Benchmark (AMB) scorer. Character Recall@5 is the share of marked evidence characters recovered in the first five hits, averaged across queries. Character Precision@5 is the share of located returned characters that overlap marked evidence. The protocol scored retrieval directly, with zero answer-generation or judge calls. [Benchmark paper](https://arxiv.org/abs/2408.10343) · [Pinned scorer](https://github.com/vectorize-io/agent-memory-benchmark/blob/01bd83f3fa5245d6be3986cfab81fdd828f26acd/src/memory_bench/dataset/knowledge.py) · [Published Hindsight archive](https://raw.githubusercontent.com/vectorize-io/agent-memory-benchmark/01bd83f3fa5245d6be3986cfab81fdd828f26acd/outputs/legalbench-rag/hindsight-no-filenames/retrieval/mini.json.gz)

| Measurement | OAM, document-guided Normal | Hindsight, published neutral-filename run |
| --- | ---: | ---: |
| Character Recall@5 | **88.45%** | 87.22% |
| Character Precision@5 | **4.05%** | 3.83% |
| Mean AMB-formatted context tokens | **3,702** | 3,821 |
| Retrieval p50 | 3.388 s | 3.251 s |
| Retrieval p95 | **5.693 s** | 7.984 s |
| Queries with zero recall | **72** | 84 |

OAM's native context includes citation metadata and averaged **3,993 tokens** under its **4,096-token cap**. The table uses the Agent Memory Benchmark formatter for both systems. Retrieval latency comes from the respective recorded environments.

## 2. Configuration used

| Recorded setting | Value |
| --- | --- |
| OAM checkout | Recorded HEAD `905cba2685debebe41436aa8eb6958bcd82fa94e`. Equivalence to a clean build at that commit remains unverified. |
| Index | Fresh plain-text Resource index using neutral document IDs, with abstract generation disabled |
| Embeddings | Local `BAAI/bge-small-en-v1.5`, prepending the first 40 words of each document to each passage, with a 512-WordPiece input limit |
| Passage length | Target 384 estimated tokens, maximum 512 |
| Recall | Normal, `search.resource_document_guidance: true`, 4,096 native context tokens, and at most five hits scored |
| Ranking | Per-term lexical matching, reciprocal rank fusion offset 20, up to 144 fused candidates and 144 reranker candidates |
| Reranker | `deepseek-flash` with reasoning disabled |
| Load | Four concurrent recall clients |

The opening-embedding recipe used `resource.plain_text_embedding_opening: true`. The query embedding used the complete original question. The passage-body embedding comparison scored **86.41% Recall@5**. With source openings, MAUD and ContractNLI gained recall and PrivacyQA regressed. Document guidance and source-opening embeddings were benchmark overrides. Both are disabled in the product defaults. [Product defaults](../../configs/defaults.yaml) · [Recorded configuration](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/legalbench-ragmini-20261125/run-config.json)

## 3. Recompute the saved result

Each CSV row records a query's character recall, saved context count, and latency. Average `character_recall_at_5` across all **776 rows** to recover **88.45%** and count its zero values to recover **72** zero-recall queries. An independent replay of the saved native responses reproduced all 776 per-query scores. The CSV supports aggregate recomputation, while repeating source matching or retrieval requires the original corpus and runtime. [OAMB report](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/legalbench-ragmini-20261125/README.md) · [Per-query metrics](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/legalbench-ragmini-20261125/scores.csv)

[Benchmark results](../benchmarks.md)
