# Choosing a local embedding model for English and Chinese

[OAM evaluation results](../benchmarks.md)

## Overview

In a December 6, 2026 short-text test with the same hardware, software and bfloat16 (BF16) precision, EmbeddingGemma 2 placed the correct passage first **82/96 (85.4%)** times with model-recommended formatting. Qwen3-Embedding-0.6B reached **76/96 (79.2%)** and led Chinese-to-Chinese by one case. Both placed the correct passage in the top three on every ranking. The test measures embedding similarity on synthetic passages. Image retrieval and end-to-end OAM recall require separate measurements.

## 1. Test setup

The test uses 24 distinct search intents, each phrased in English and Simplified Chinese, and 36 passages in each language. Twelve topics have three passages each, including close distractors that differ in details such as time, status or location. Each query has one labeled correct passage in the target language and ranks all 36 passages. The four query-to-passage language directions give 96 rankings per model and formatting condition. They reuse the 24 intents. [Frozen synthetic test cases](gemma-2-qwen3-bf16-cases.json)

| Setting | EmbeddingGemma 2 | Qwen3-Embedding-0.6B |
| --- | --- | --- |
| Checkpoint ID | `google/embeddinggemma-2` | `Qwen/Qwen3-Embedding-0.6B` |
| Checkpoint revision | `f9972ac22e696a105c482202646979e33e4b5a1e` | `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` |
| Output dimensions | 768 | 1,024 |
| Precision | BF16 | BF16 |

Both models ran locally on an Apple M4 Pro GPU using Metal Performance Shaders (MPS), Sentence Transformers 6.2.0, Transformers 5.22.2 and PyTorch 2.13.0. The run verified BF16 floating-point parameters, text encoder outputs and final embedding tensors on the GPU, with CPU fallback disabled. Inputs were encoded in batches of up to 16. The run used zero paid model calls. [Gemma checkpoint](https://huggingface.co/google/embeddinggemma-2/tree/f9972ac22e696a105c482202646979e33e4b5a1e) · [Qwen checkpoint](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/tree/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3)

- **Plain inputs** use the original query and passage text.
- **Formatted Gemma inputs** use `task: search result | query: {query}` and `title: none | text: {passage}`. [Gemma model card](https://gemma.ai/models/embeddinggemma/model-card-v2/#1-task-instruction-prefixes)
- **Formatted Qwen inputs** place the instruction below on the first line and `Query:{query}` on the second. The instruction is the same for both languages and passages use their original text. [Qwen model card](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B#transformers-usage)

```text
Instruct: Given a web search query, retrieve relevant passages that answer the query
Query:{query}
```

## 2. Results

Gemma placed more correct passages first in English-to-English and in both cross-language directions. Qwen led Chinese-to-Chinese under both input formats.

```text
Formatted inputs · difference in top-1 hits (Gemma minus Qwen, out of 24)

                       Qwen leads | Gemma leads
English → English                 | ███  +3
Chinese → Chinese               █ |      -1
English → Chinese                 | ██   +2
Chinese → English                 | ██   +2
```

Each cell shows the number of top-1 hits and mean reciprocal rank (MRR), which averages `1 / rank` for the correct passage. Top-1 and top-3 count rankings where the correct passage appears first or within the first three, respectively. [All 384 per-query outcomes](gemma-2-qwen3-bf16-ranks.csv)

| Query → passage | Gemma formatted | Qwen formatted | Gemma plain | Qwen plain |
| --- | ---: | ---: | ---: | ---: |
| English → English | **21/24 · 0.938** | 18/24 · 0.861 | **21/24 · 0.938** | 18/24 · 0.861 |
| Chinese → Chinese | 19/24 · 0.896 | **20/24 · 0.917** | 20/24 · 0.910 | **22/24 · 0.958** |
| English → Chinese | **21/24 · 0.931** | 19/24 · 0.882 | **19/24 · 0.889** | 18/24 · 0.868 |
| Chinese → English | **21/24 · 0.938** | 19/24 · 0.896 | **19/24 · 0.896** | 17/24 · 0.847 |
| Overall | **82/96 · 0.925** | 76/96 · 0.889 | **79/96 · 0.908** | 75/96 · 0.884 |

Top-3 was **96/96** for each model under both formats. Comparing the full ranks in the formatted condition, Gemma ranked the correct passage higher on 14 of the 96 paired rankings, Qwen on seven, and 75 tied. With plain inputs the counts were 13, seven and 76.

Every one of the 72 first-place misses came from a same-topic distractor. Three examples use formatted inputs.

| Case | What ranked first |
| --- | --- |
| Saturday airport bus, English → English | Both ranked the Saturday airport train first. The correct bus passage ranked second for Gemma and third for Qwen. |
| Rainy school pickup, Chinese → Chinese | Qwen chose the covered east entrance first. Gemma chose the clear-weather playground gate and ranked the east entrance second. |
| Valid apartment alarm backup code, English → English | Gemma chose the valid code in the first-aid kit first. Qwen chose an outdated code and ranked the valid one third. |

An initial run with FP32 Gemma and a Q8_0 Qwen endpoint gave 81/96 and 78/96 top-1 hits with formatted inputs. The differences between runs reflect changes in precision, Qwen's checkpoint and the serving software together.

## 3. Practical tips for OAM

1. **Check your language mix.** Gemma is a candidate for English and bilingual retrieval. If most searches and passages are in Chinese, include representative Chinese-to-Chinese cases before choosing a model. Check first-place accuracy and whether useful evidence survives in the candidate list.
2. **Test the endpoint with your actual inputs.** In this run, query and passage formatting changed some rankings. The two models reached the same top-3 ceiling on this small corpus, where each query competed against just 36 passages. A deployment decision also needs realistic corpus sizes, representative image queries where applicable, and OAM's returned context.
3. **Plan index compatibility before switching.** Set `index.embedding_dimensions` to match the endpoint before initializing a fresh database. This run used 768 dimensions for Gemma and 1,024 for Qwen. Re-embed existing content with the new model before querying it. For page-image retrieval, verify that the serving endpoint produces image vectors in the same space as its text vectors before enabling `image_embeddings`. [OAM model configuration](../operations.md#1-configuration) · [Resource page settings](../../configs/README.md#resource-ranking-pipeline-choices)

## 4. Check or repeat the comparison

1. Read the `queries` and `passages` objects in the frozen JSON. Keys are stable IDs. The `en` and `zh` values hold the two language variants. Each query's `gold` field names its correct passage. The fixture SHA-256 is `266733bbb9529adf0f81fd187bb50a1234351f82324ab0fb718007cda07d6b6c`. [Test cases](gemma-2-qwen3-bf16-cases.json)
2. Load the pinned checkpoints with BF16 on the same device and Sentence Transformers runtime. Encode the plain or formatted strings from section 1, using `prompt=""` when passing manually formatted strings to `encode` to avoid adding another instruction. For each direction, normalize the vectors to unit length and rank the 36 target-language passages by descending dot product, which equals cosine similarity for unit vectors. Break an exact tie by passage ID.
3. To check the recorded results without loading models, group the CSV rows by `model`, `condition`, `query_language` and `passage_language`. Count `rank == 1` for top-1 and `rank <= 3` for top-3, and average `1 / rank` for MRR. Join `query_id`, `gold` and `top1` to the fixture to inspect a result. [Per-query outcomes](gemma-2-qwen3-bf16-ranks.csv)
