# Choose query and passage formats for your embedding model

## Overview

An embedding prefix is text added to a query or passage before encoding. OAM adds the search prefix by default for `google/embeddinggemma-2`, `embeddinggemma-2` and the bundled `embeddinggemma-2-onnx-q4`. All other model IDs, including `kinfra-vl-embedding-2b`, default to an empty query prefix. Check whether the serving layer applies its own instructions before setting a literal prefix in OAM.

## 1. EmbeddingGemma 2

OAM uses Google's full search formats by default for EmbeddingGemma 2. Untitled chunks use `title: none`. The title-aware Resource format includes a title when one is available. [Google EmbeddingGemma 2 model card](https://gemma.ai/models/embeddinggemma/model-card-v2/#1-task-instruction-prefixes)

```text
Query:   task: search result | query: {query}
Passage: title: none | text: {passage}
```

For a new Light Resource such as `annual-report_2026.md`, OAM embeds a passage as `title: annual report 2026 | text: {passage}`. For a generic name such as `scan_003.md`, the first text passage supplies up to 40 words, counting each Han character separately. Hints are limited to 256 characters. OAM skips an opening that would repeat a whole single passage and drops the hint if it would displace passage text. A literal passage prefix, including an empty string, disables automatic hints. [Resource indexing](indexing-retrieval.md)

In two local dense-retrieval tests on synthetic English and Simplified Chinese text, the full pair put the labeled passage in the top three for 50/50 and 48/48 searches, tying for best coverage on both. The shortened `"title: "` passage prefix reached 49/50 and 48/48.

## 2. Qwen3-Embedding-0.6B

Qwen’s June 2025 technical report describes adding task instructions to retrieval queries and embedding passages as raw text. For a raw-text endpoint, follow that format and tailor the instruction to what your searches should retrieve. [Qwen3 Embedding technical report](https://arxiv.org/html/2506.05176v1#S2) · [Qwen3-Embedding-0.6B model card](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B#transformers-usage)

Here is an example deployment setting for raw-text Qwen retrieval.

```yaml
models:
  embedding:
    query_prefix: "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
    passage_prefix: ""
```

## 3. Override a prefix through the API

Send `query_prefix` with a recall or search request. Send `passage_prefix` with a retain request or in the metadata of a Resource upload. Each replaces the effective prefix for its own input. Omit the field or send null to inherit. Send `""` for raw text. A supplied string is concatenated literally, including trailing spaces. [Request examples and routes](api.md)

A query override takes effect on that search. A passage override applies when OAM encodes that retained source. Using a different passage format can leave old and new vectors encoded under different conventions. Re-embed existing content when you need a consistent passage format across the index.

## 4. Test the query prefix with KinFRA

The [opt-in comparison](../tests/integration/test_kinfra_query_prefix.py) ranks the same 12 raw synthetic Chinese passages for 16 queries with and without the Gemma search prefix. It uses `kinfra-vl-embedding-2b` and makes 44 potentially billable embedding requests. Export the matching `OAM_EMBEDDING_URL` and `OAM_EMBEDDING_KEY` in your shell using the [TokenHub settings](operations.md#vector-index-policy).

```bash
OAM_TEST_LIVE_KINFRA=1 uv run pytest -q -s tests/integration/test_kinfra_query_prefix.py::test_live_kinfra_query_prefix
```

Compare the target passage's rank and cosine similarity margin over its closest competitor. A positive margin means the target ranked first. Ties count against the target. These measurements cover dense similarity only. The test leaves the database and OAM defaults unchanged.
