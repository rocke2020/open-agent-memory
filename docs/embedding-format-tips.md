# Choose query and passage formats for your embedding model

## Overview

An embedding prefix is text added to a query or passage before encoding. Use the format documented for your embedding model and endpoint. Check whether the serving layer applies that format before setting literal prefixes in OAM.

## 1. EmbeddingGemma 2

OAM uses Google's full search formats by default for EmbeddingGemma 2. Untitled chunks use `title: none`. The title-aware Resource format includes a title when one is available. [Google EmbeddingGemma 2 model card](https://gemma.ai/models/embeddinggemma/model-card-v2/#1-task-instruction-prefixes)

```text
Query:   task: search result | query: {query}
Passage: title: none | text: {passage}
```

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
