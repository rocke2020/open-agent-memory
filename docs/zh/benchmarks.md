# Open Agent Memory 评测结果

[中文文档](README.md) · [English](../benchmarks.md)

## 概述

每份评测报告均记录测量结果、实际使用的配置，以及可用于离线复算的证据。

| 评测 | OAM 结果 | 报告 |
| --- | --- | --- |
| LongMemEval S | **476/500（95.2%）**，上下文上限 8,000 tokens | [11 月 22 日评测（英文）](../benchmarks/lme500-20261122.md) |
| Chat Memory Benchmark 1.0（中文） | 原始评测 **663/714（92.86%）**，定向复测后增量结果为 **667/714（93.42%）** | [12 月 18 日评测及与 OpenViking、Hindsight 的对比（英文）](../benchmarks/chat-memory-20261218.md) |
| BEAM-10M | Normal 模式上限 12,000 个 token，**平均评分 84.49%（178/200）**。评测程序辅助补充原文的实验结果为 **85.24%（179/200）** | [11 月 27 日评测（英文）](../benchmarks/beam10m-20261127.md) |
| LegalBench-RAG mini | 在 776 条查询上达到 **88.45% 字符级 Recall@5** | [11 月 25 日评测（英文）](../benchmarks/legalbench-ragmini-20261125.md) |
| ViDoRe V3 Finance English | Markdown 的 nDCG@10 / Recall@10 为 **72.61% / 75.66%**，PDF 为 **74.77% / 79.10%** | [11 月 29 日评测（英文）](../benchmarks/vidore-v3-finance-en-20261129.md) |

选择本地向量模型时，可参考 EmbeddingGemma 2 和 Qwen3-Embedding-0.6B 在相同运行环境下的 BF16 文本对比，涵盖英文、简体中文及跨语言检索。[向量模型对比（英文）](../benchmarks/gemma-2-qwen3-embedding-bf16.md)

## 1. LongMemEval S 的 8k 与 18k 结果

<a id="1-latest-longmemeval-s-476500-at-18k"></a>
<a id="answer-and-judge-variability"></a><a id="回答和评判的波动"></a>

LongMemEval S 报告包含 [8k 与 18k 的结果](../benchmarks/lme500-20261122.md)、[11 月 17 日存档与补测](../benchmarks/lme500-20261122.md#3-november-17-normal-fts-archive-and-follow-up)，以及[回答和评判的波动实例](../benchmarks/lme500-20261122.md#answer-and-judge-variability)。

## 2. 较早的同上下文回答模型比较

参见[同上下文下得分 466/500 和 463/500 的比较](../benchmarks/lme500-20261122.md#6-earlier-same-context-answer-model-comparison)。

## 3. BEAM-10M

<a id="beam-10m-matched-replay"></a>
<a id="november-19-beam-10m"></a>
<a id="november-19-oam-and-hindsight-comparison"></a>

BEAM-10M 报告包含 [11 月 27 日评测结果](../benchmarks/beam10m-20261127.md)、[Past.dev 配对重放](../benchmarks/beam10m-20261127.md#beam-10m-matched-replay)，以及 [11 月 19 日 Hindsight 对比](../benchmarks/beam10m-20261127.md#november-19-beam-10m)。

<a id="legalbench-rag-mini"></a>

## 4. LegalBench-RAG mini

参见 [11 月 25 日评测和文档检索配置](../benchmarks/legalbench-ragmini-20261125.md)。

## 5. 检查和复算已保存结果

[OAMB 结果索引](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/README.md)汇总每项评测的最终运行配置及可用证据。单项报告列明可用保存文件复算的结果，以及需要原运行环境或索引的部分。新评测应在 OAMB 记录实际使用的 OAM 提交或源码构建与生效配置。如果索引与召回使用了不同构建，应记录两者。OAMB 运行器、数据集、提示词及评分器的版本分别记录。

在 OAMB 检出目录运行以下测试，复算其中已归档的评测结果。中文对话评测及定向复测单独记录在报告中。

```bash
git clone https://github.com/rocke2020/open-agent-memory-benchmark.git
cd open-agent-memory-benchmark
uv sync --locked
uv run --locked pytest -q tests/test_public_eval_results.py tests/reporting/test_benchmark_reproduction.py
```
