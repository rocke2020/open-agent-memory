# Open Agent Memory on Chat Memory Benchmark 1.0 (December 18, 2026)

## Overview

**Original evaluation · 663/714 (92.86%).** The incremental result was **667/714 (93.42%)**. Four targeted retrieval fixes added one correct answer each, a difference of 0.56 percentage points. Open Agent Memory (OAM) indexed six simulated users’ conversations in Chinese with the v14 extraction prompt. DeepSeek Flash answered each question using Fast Bigram retrieval and recent conversation history.

| Result | Correct | Graded misses | No valid judgment | Accuracy |
| --- | ---: | ---: | ---: | ---: |
| Original campaign | 663 | 49 | 2 | 92.86% |
| With four credited recoveries | 667 | 45 | 2 | 93.42% |

**How we counted the results.** After reviewing the original misses, we credited four recoveries using the first valid answer and judgment for each corrected context. We retained the original outcomes for the other 710 questions. This retrospective result combines builds. We checked retrieval on all 714 questions for the latest fix, but did not regenerate and grade all 714 answers. Focusing on known misses can overstate improvement if a change also hurts previously correct answers.

### Published results for the same 714 questions

| System and tested version | Whole answers passed | Accuracy | Judge |
| --- | ---: | ---: | --- |
| OAM, December development builds with prompt v14 | 663/714 | 92.86% | DeepSeek Flash |
| [OpenViking 0.5.2.1](https://github.com/volcengine/OpenViking/tree/f5e6203033a13469c3d9a937f2ca39492ea69c51) | 555/714 | 77.73% | Codex, initial grades |
| [Hindsight 1.2.0](https://github.com/vectorize-io/hindsight/tree/34a138684a899b6ec34175f7a2b633860466d289) | 513/714 | 71.85% | Codex, initial grades |

OAM’s original run had 108 more passes than OpenViking and 150 more than Hindsight, differences of 15.13 and 21.01 percentage points. We matched all 714 question IDs against both published answer sets. The benchmark maintainers ran OpenViking and Hindsight separately. OpenViking read snapshots at each cutoff. Hindsight used native recall on cloned memory banks with its default local embedding and reranking settings. Both supplied up to six recent turns and used DeepSeek for answers. [November 4 scores](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/results/2026-11-04.md) · [Tested versions and settings](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/docs/tested-configurations.md) · [Answer sets](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/results/answers/README.md)

These are historical results from different judges and retrieval configurations. The exact answer model settings also vary or are unavailable. The differences cannot be attributed to the memory engines alone. OAM’s evaluation spanned development builds and predates the 0.3.5 release. The published comparison gives no equivalent retrieval timings for the other two systems.

## 1. Accuracy by delay

The highest incremental accuracy was 94.83% at 15 days. The lowest was 90.42% at 45 days. The 45-day group accounted for 16 of the 47 questions that received no credit.

| Time since last mention | Questions | OAM original | OpenViking | Hindsight | OAM incremental | OAM incremental accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Same day | 189 | 177 | 142 | 164 | 177 | 93.65% |
| 3 days | 184 | 173 | 142 | 142 | 174 | 94.57% |
| 15 days | 174 | 163 | 133 | 108 | 165 | 94.83% |
| 45 days | 167 | 150 | 138 | 99 | 151 | 90.42% |
| All | 714 | 663 | 555 | 513 | 667 | 93.42% |

The middle columns count whole answers that passed. At 45 days, OAM’s original run passed 150 of 167 questions (89.82%), OpenViking passed 138 (82.63%) and Hindsight passed 99 (59.28%). [Published breakdown by delay](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/results/2026-11-04.md)

The delay measures the simulated time since the most recent mention of information needed for the answer. The 714 questions cover 190 underlying cases. Several questions can test the same event at different times.

## 2. Accuracy by user history

| User history | Questions | Original passes | Incremental passes | Incremental accuracy |
| --- | ---: | ---: | ---: | ---: |
| P01 | 88 | 85 | 85 | 96.59% |
| P12 | 79 | 74 | 76 | 96.20% |
| P14 | 82 | 69 | 70 | 85.37% |
| P16 | 123 | 115 | 115 | 93.50% |
| P17 | 172 | 155 | 156 | 90.70% |
| P20 | 170 | 165 | 165 | 97.06% |
| All | 714 | 663 | 667 | 93.42% |

The histories differ in topic, length and question mix. The results describe these histories. We used the benchmark during development, so performance on unseen conversations remains unmeasured.

## 3. What the four retrieval fixes changed

**An updated quotation, three days later.** The user first said that an installer had measured a lightbox. Later, the user received a quote and asked the installer to hold production. OAM had stored both messages. When the original message ranked ahead of its extracted fact, retrieval missed the linked update. The fix accepts either ordering. The new answer reported both the quote and the hold.

**The same quotation, 45 days later.** Keyword search found the earlier measurement, but semantic search missed it. OAM now checks whether a later statement explicitly refers to the one fact associated with the named subject. The revised rule skips facts that also mention another indexed entity. This prevented an unrelated moving update from appearing in two questions about a court employee’s job. With the original 45-day history cutoff, the first corrected answer was “师傅已发来报价，用户让他先别排制作。” It passed the original rubric.

We compared retrieval with and without this last fix on all 714 questions. On the retained indexes, 712 contexts were identical. Only the 15-day and 45-day lightbox questions gained the relevant update. The indexes included later history for many questions, so we used this comparison only to check for regressions. At the original cutoffs, the 15-day answer already passed. Only the 45-day answer earned an additional point from this fix.

**A change in a story, 15 days later.** The user replaced a white flower in a story with a blank ticket. Semantic and keyword searches found different facts from the same message. The message itself fell outside the answer context. The fix let the complete message replace one optional passage. When asked what had replaced the white flower, DeepSeek Flash answered “换成了一张空白车票。”

**An assistant’s proposed edit, 15 days later.** In a ferry story, the user wanted a character to discover a button more slowly. The original answer could describe the request but missed the proposal. The revised context included the assistant’s suggestion that the character reach for matches, touch cold copper and feel the heat two steps later. The first answer with that context gave the correct date and the proposed sequence.

The initial rule also brought an unrelated song recommendation into a food question. We tightened the rule to require evidence that the reply continues the preceding assistant message. We screened all 2,142 saved searches and found 12 questions where the rule could apply, all from one user history. We replayed three saved Fast candidate lists per question in both Fast and Normal modes. Each of the six ferry replays added only the missing proposal. The other 66 contexts remained unchanged, including the food question.

For scoring, we used the first Fast search for the ferry question. Its corrected context grew from 11,563 to 11,654 tokens. The complete answer input exactly matched the one used in an earlier diagnostic, so we reused that answer and judgment. The other replays served only to check retrieval.

All four checks used the original questions, recent conversations, answer instructions and grading criteria. The three-day quotation check used a preserved index with three additional turns. Its returned evidence was available by the original cutoff, and replaying the selection with the original records reproduced the corrected context. The 45-day quotation, ticket and ferry checks reused the original search candidates. Other diagnostic reruns received no additional credit.

## 4. Retrieval and resource use

We measured retrieval on the initial campaign. Each question used its first response for answering. Two additional requests measured latency. All 2,142 timings include query embedding and exclude answer generation.

| Measure | Result |
| --- | ---: |
| Median retrieval time | 197.2 ms |
| 95th percentile retrieval time | 278.8 ms |
| Mean retrieved history | 10,768 tokens |
| Mean complete answer input | 12,118 tokens |
| Estimated unrelated share of retrieved text | 41.71% |

Reviewers found complete supporting evidence in 691 retrieved contexts, partial evidence in 16 and no supporting evidence in six. One assessment was uncertain. The answer model could also use the six most recent exchanges, so a correct answer did not always require retrieval.

Across three indexes with overlapping histories, OAM spent 4.44 hours processing writes and used 30,071,002 reported generation tokens for indexing. We counted concurrent writes once within each index and summed the three durations. Thirteen indexing requests lacked usage data. Generation totals include reported retries and reasoning tokens and exclude embeddings.

## 5. Evaluation method

We used the [Chinese conversational benchmark](https://github.com/Ornn8/chat-memory-benchmark/tree/bf16944da69146644d87984f2772f1256a974354) with its original question times and binary grading rubric. Each answer had to satisfy all required facts and the benchmark’s privacy and factuality rules. Invalid judgments that exhausted the permitted retries received zero credit.

OAM indexed the original exchanges in chronological order. Fast retrieval combined overlapping Chinese character pairs with semantic search using Qwen3-Embedding-0.6B. The retrieval limit was 12,000 tokens. Profile and Insights were disabled. DeepSeek Flash used low reasoning effort for extraction and maximum effort for answering and judging, with separate requests for the answer and the judgment.

We verified that the four corrected contexts contained the missing source evidence. We counted a recovery only when the corrected context supplied missing evidence and the answer passed the original rubric. For example, another fix recovered an earlier instruction about how to address the user. The answer still reversed the speakers’ roles, so the question remained a miss.
