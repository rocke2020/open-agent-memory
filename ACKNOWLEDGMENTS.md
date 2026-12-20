# Acknowledgments

OAM thanks the maintainers and contributors of [Hindsight](https://github.com/vectorize-io/hindsight), [OpenViking](https://github.com/volcengine/OpenViking), [Mem0](https://github.com/mem0ai/mem0), [MemOS](https://github.com/MemTensor/MemOS), [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory), and [gbrain](https://github.com/garrytan/gbrain). Their work inspired me as I built OAM, and their open-source designs and implementations informed our study of indexing, retrieval, memory lifecycle and integration boundaries. These acknowledgments do not imply affiliation, endorsement or matched benchmark results.

We also thank the authors of [Chat Memory Benchmark](https://github.com/Ornn8/chat-memory-benchmark), [LongMemEval](https://github.com/xiaowu0162/LongMemEval) and [BEAM](https://github.com/mohammadtavakoli78/BEAM) for the benchmarks used in our evaluations. Dataset attribution, licenses and evaluation details accompany the published benchmark reports.

Thank you to António Loison and the other ViDoRe V3 authors, annotators and maintainers for publishing the benchmark and making it possible to measure how well OAM retrieves relevant pages from annual reports. [ViDoRe V3 paper](https://arxiv.org/abs/2601.08620) · [Official dataset collection](https://huggingface.co/collections/vidore/vidore-benchmark-v3) · [ViDoRe benchmark code on GitHub](https://github.com/illuin-tech/vidore-benchmark)

We are grateful to the researchers and annotators behind [LegalBench-RAG mini](https://arxiv.org/html/2408.10343#S3.SS3.SSS2) for making it possible to measure how precisely OAM retrieves evidence from legal texts.

Adapted extraction-overflow splitting and retry code retains its MIT notice and copyright in [Third-Party Components](THIRD_PARTY.md) and the accompanying license file. Dependency, tokenizer, document-rendering and fixture-font notices remain in that inventory and their distributed license texts. OAM also thanks the Qwen Team for the tokenizer assets used within the licensed boundaries described there.
