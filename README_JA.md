# Open Agent Memory

**日常の AI エージェントに、役立つメモリを。**

[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[![Open Agent Memory MCP サーバー](https://glama.ai/mcp/servers/rocke2020/open-agent-memory/badges/score.svg)](https://glama.ai/mcp/servers/rocke2020/open-agent-memory)

[はじめに](#はじめに) · [性能](#パフォーマンスと精度) · [エージェント連携](#エージェントを接続する) · [ドキュメント（英語）](docs/README.md) · [リリース](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）は、AI エージェント向けの完全にオープンソースのメモリエンジンです。会話をまたいで有用な事実、好み、経験を記憶し、エージェントが必要とするときに、関連する証拠を出典付きで取り出します。

## OAM を作り始めた理由

子どもの頃、『ドラえもん』を見るのが大好きでした。今は、AI があれば、一人ひとりが自分のドラえもんを作れるかもしれないと思っています。私のドラえもんには、長く覚えておく価値のあることを見分けてほしいです。私のことをよく理解して、思いがけない形で役に立つリマインダーをくれたらうれしいです。今はデジタルの相棒ですが、いつかは体を持つ日も来るかもしれません。

2026 年 3 月、OpenClaw を個人用のエージェントとして使い始めました。最初は OpenClaw 標準のメモリ機能を使い、その後 TencentDB Agent Memory、OpenViking、Mem0、Hindsight を試しました。仕組みをもっと知りたくなり、これらのプロジェクトで Issue を立てたり、プルリクエストを送ったりしました。

2026 年 8 月から 9 月にかけて、1 か月間、余暇を使って Hindsight、Mem0、OpenViking を比較しました。小規模な評価でしたが、どのシステムもできるだけ公平に試すよう心がけました。Hindsight の検索精度には驚きました。OpenViking やほかのエージェント向けメモリシステムの設計にも感心しました。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

この評価をきっかけに、個人用エージェント向けのオープンソースのメモリエンジンとして OAM を作り始めました。2026 年 9 月に OpenClaw で OAM を毎日使うようになり、その後、使うエージェントを DeepSeek Harness に切り替えました。OAM の記憶やエンティティ、洞察を読み返していると、自分でも気づいていなかった一面が見えてくることがあります。

私は、エージェントとその記憶システムがそれぞれ何を担うかを意識しています。OAM は根拠やエンティティを検索し、洞察やプロファイルを生成します。もう一度検索するか、次に何を尋ねるかはエージェントが決めます。OAM が抽出した記憶を確認したところ、ほとんどの場合、一つの事実に出来事とその理由の両方が含まれていました。たとえば「Acme が研究所を閉鎖したので、私は 2024 年に Beta に入社した」という一文で、何が起きたかも、その理由も分かります。二つの記録に分けてから結び直すと、エージェントが受け取る根拠は同じでも、情報が分散して話を追いにくくなります。最初の検索で肝心の理由が分からなければ、エージェントは ReAct ループの中で必要な情報を見極め、問いを絞ってもう一度記憶を検索できます。こうした観察や日々の利用、LongMemEval S と BEAM-10M での評価を踏まえ、因果リンクの抽出と検索はどちらも既定でオフにしています。

## ちょっと待って、何を売ってるの？

何も売っていません。自分のエージェントのために OAM を作り、コミュニティにも公開しました。OpenClaw 標準のメモリ機能、Hindsight、OpenViking、Mem0、TencentDB Agent Memory を使い、ほかのメモリプロジェクトのドキュメントも読みました。そうした経験や gbrain から多くを学びました。試したシステムに、私の求めるものはありませんでした。

私が欲しかったのは、記憶をすばやく検索でき、複数のマシンで自分で運用できる、完全にオープンソースのメモリエンジンです。だから Open Agent Memory と名付けました。今後の方向性に納得できなければ、フォークして、自分が使いたいバージョンを自分の名前とブランドで公開できます。

## パフォーマンスと精度

![ViDoRe V3 Finance English と各検索ベンチマーク：関連度スコア、正答率、平均評価点、平均コンテキストトークン数](docs/assets/memory-performance.svg)

OAM は同じ問題と評価指標で、LongMemEval S と BEAM-10M の両方で図に示した比較対象を上回りました。最も低価格な部類に入る視覚言語モデルを 2 つ使用しました。**DeepSeek Flash** が両ベンチマークのインデックス構築時に記憶に残す事実を抽出し、**MiniMax M3.1 Flash** が両評価で回答と判定を行いました。

### LongMemEval S (LME-500)

OAM は **8,000 トークンの上限**で **476/500 問（95.2%）** に正答しました。OAM の Fast 全文検索（FTS）と BM25 の評価で保存済みコンテキストは平均 **7,990** トークン、Hindsight の公開結果 **473/500（94.6%）** では **43,125** トークンでした。OAM の 18k Normal FTS 評価は **478/500（95.6%）** でした。8k の評価はアダプター経由で既存の L1 インデックスを再利用し、平均コンテキストは 18k の評価より **29.8% 少なく**なりました。[LME-500 の評価方法と結果](docs/benchmarks/lme500-20261122.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

OAM は **12,000 トークンの検索コンテキスト上限**で **平均評価点 85.24%**、**179/200 問合格**を達成しました。11 月 27 日の評価は、1,000 万トークン規模の会話 10 件にわたる全 200 問を対象としています。OAM の Normal 検索を使用し、評価プログラムに原文を補う実験的な処理を加えました。[BEAM-10M の評価方法と結果](docs/benchmarks/beam10m-20261127.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

OAM は、Past.dev の公開比較表で最高の **85.03%** を上回り、Hindsight の公開スコア **64.08%** より **21.16 ポイント高く、合格数も 32 問多く**なりました。検索コンテキストの平均は OAM が **11,973** トークン、Hindsight が **27,373** トークンで、OAM は **56.26% 少ない**結果でした。3 件の評価はすべて同じ 200 問を対象としています。OAM は Past.dev のプロンプトと採点ルールを使用しました。[Past.dev の比較表](https://past.dev/benchmarks/beam) · [OAMB の比較方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md)

**Past.dev との同条件での再評価**では、双方に同じ 12,000 トークンの上限とプロンプトを適用し、MiniMax M3.1 Flash の adaptive モードで回答と判定を行いました。OAM は **85.49%（180/200 問合格）**、Past.dev の保存済み検索結果は **80.54%（172/200 問合格）** で、OAM が **4.95 ポイント**上回りました。平均コンテキストはそれぞれ **11,973** トークンと **10,142** トークンでした。[再評価の詳細](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

回答・判定モデルを再実行すると、スコアが変わることがあります。[同じ入力を使った MiniMax の実例](docs/benchmarks/lme500-20261122.md#answer-and-judge-variability)では、一方の回答は正解、もう一方は不正解でした。これは観測された変動の例であり、その発生頻度を示すものではありません。

### ViDoRe V3 Finance English

**2,942 ページ**を対象に、各形式で全 **309 クエリ**を評価しました。OAM の **nDCG@10 / Recall@10** は、Markdown で **72.61% / 75.66%**、PDF で **74.77% / 79.10%** でした。2 指標の合計は、Hindsight の公開結果を Markdown で **0.609 ポイント**、PDF で **0.526 ポイント**上回りました。呼び出し側の p95 レイテンシーは、Markdown で **2.205 秒対 5.005 秒**、PDF で **4.631 秒対 6.206 秒**でした。OAM はページを順位付けするネイティブの Resource 検索を使用し、返却する根拠の上限を **8,000 トークン**に設定しました。[ViDoRe V3 Finance English の評価方法と結果](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

### LegalBench-RAG mini

OAM の文書検索の文字単位 **Recall@5 は 88.45%**、Hindsight の公開結果は **87.22%** でした。全 **776 クエリ**と **714 文書**を対象に、上位 5 件で取得できた正解根拠の文字の割合を平均しました。Agent Memory Benchmark の形式で計測した平均コンテキストは、OAM が **3,702** トークン、Hindsight が **3,821** トークンでした。OAM は文書単位の候補選定を組み込んだ Normal 検索を使い、OAM 本体のコンテキスト上限は **4,096 トークン**でした。[LegalBench-RAG mini の評価方法と結果](docs/benchmarks/legalbench-ragmini-20261125.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/legalbench-ragmini-20261125)

[評価結果と方法](docs/benchmarks.md) · [OAMB の評価結果一覧](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/README.md)

## OAM でできること

- **セッションをまたいで記憶。** 役立つ好み、決定、経験を保存し、新しい会話でもエージェントが利用できます。
- **証拠を確認。** 検索したメモリから元のメッセージを辿れます。Memory Inspector でメモリの閲覧や削除ができます。
- **会話と文書をまとめて検索。** 学習メモリとともに、ソースコード、Office 文書、PDF、画像、ウェブページのスナップショットを検索し、引用元を確認できます。[対応形式とインポート](docs/api.md#3-retain-and-recall)
- **複数のプロファイルを保存。** 既定のプロファイルはパーソナライズに使い、追加の名前付きプロファイルには、継続的に追いたい質問への回答をメモリから生成して保存できます。各プロファイルは手動または自動で更新できます。[Profiles ガイド（英語）](docs/profiles.md)
- **データとモデルを自分で管理。** PostgreSQL/pgvector でセルフホストし、独自のエンドポイントを設定し、検索コンテキストの予算を制御できます。

## はじめに

DSH の Web 版では、ソースビルドの個人メモリ設定に DeepSeek の API キーを入力するだけで、内蔵の埋め込みモデルをローカルで利用できます。[DSH の個人メモリ設定（英語）](integrations/dsh/README.md#personal-setup-in-dsh-web)

### Docker イメージの種類

| イメージ | PostgreSQL | セマンティック埋め込み | 用途 | セットアップ |
| --- | --- | --- | --- | --- |
| `open-agent-memory` | 別途稼働する PostgreSQL（pgvector 付き） | 別途設定する埋め込みサービス | 関連サービスを自分で管理するデプロイ | [Docker Compose](#1-設定を準備する) |
| `open-agent-memory-standalone` | 内蔵の PostgreSQL 18.7（pgvector 付き） | 内蔵の EmbeddingGemma 2 テキスト・画像モデル（4.40 億パラメータ、768 次元、4 ビット ONNX を CPU で実行） | 単一コンテナでのローカル利用 | [ソースからビルド（英語）](deploy/README.md#5-run-the-standalone-image) |

どちらのイメージも、テキストと画像の入力に対応した生成モデルのエンドポイントを設定して使います。以下の Compose 構成には **Docker と Compose**、**Git**、OpenAI 互換の埋め込みエンドポイントも必要です。インデックス作成では設定したモデルを使うため、プロバイダーの料金が発生する場合があります。

### 1. 設定を準備する

```bash
git clone https://github.com/rocke2020/open-agent-memory.git
cd open-agent-memory
cp deploy/.env.example deploy/.env
```

`deploy/.env` を編集します。

- `VLM_BASE_URL`、`VLM_API_KEY`、`VLM_MODEL` と `OAM_EMBEDDING_URL`、`OAM_EMBEDDING_KEY`、`OAM_EMBEDDING_MODEL` にプロバイダーの設定を指定します。
- 各データベースのパスワードと `OAM_ROOT_API_KEY` に、それぞれ異なるランダムな値を設定します。各値は `openssl rand -hex 24` で生成できます。
- embedding の既定の次元数は **1024** です。エンドポイントが別のサポート対象の次元数を返す場合は、**初期化前に** `deploy/oam.yaml` の `index.embedding_dimensions` を設定してください。[モデル設定](docs/operations.md#1-configuration)を参照してください。

### 2. OAM を起動する

```bash
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait postgres
docker compose --env-file deploy/.env -f deploy/compose.yaml run migrate
docker compose --env-file deploy/.env -f deploy/compose.yaml exec -T postgres psql -U postgres -d oam -f /bootstrap/runtime-roles.sql
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait api worker
```

コマンドが失敗した場合は、そこで止めてエラーを解決してから続けてください。Compose ファイルは Linux AMD64 または ARM64 向けの **v0.3.1** イメージを選択します。ポート、ホスト上のモデルサーバー、ソースからのビルド、レプリカ構成は[デプロイガイド](deploy/README.md)を参照してください。

### 3. 最初のメモリを保存して検索する

**Memory Inspector：<http://127.0.0.1:17333/ui/>** を開きます。[個人コレクションの作成](docs/start-here.md#2-create-your-personal-collection)、[好みの保存と検索](docs/start-here.md#3-store-and-recall-a-preference)の順に進めてください。ユーザーキーを作成し、簡単な好みを保存し、インデックス作成を待ってから、出典付きで取り出します。

最初の成功の目印は、検索した好みの出典から元のメッセージを確認できることです。その後でエージェントを接続し、新しいセッションでその好みを使うよう依頼してください。

**[最初のメモリまでの完全ガイド →](docs/start-here.md)**

## エージェントを接続する

先にサービスを起動し、ユーザーキーを作成してください。クライアントパッケージは OAM に接続するもので、サーバーを起動するものではありません。

| エージェント・アプリケーション | 接続方法 |
| --- | --- |
| Claude Code または Cursor | [MCP サーバーとクライアント設定](integrations/mcp/README.md#release-archive-installation)、Node.js 22+ |
| OpenClaw | [プラグインのインストール](integrations/openclaw/README.md#release-archive-installation)、自動検索と対象コンテンツの自動保存に対応 |
| DeepSeek Harness（DSH） | [DSH プラグイン](integrations/dsh/README.md#release-archive-installation) |
| 独自アプリケーション | [コピーして使える HTTP の例](docs/quickstart.md)と [API リファレンス](docs/api.md) |

## エージェントの記憶を確認する

![検索した証拠と元の出典を表示する Memory Inspector](docs/assets/inspect-memory.png)

Inspector では、保存した出典の閲覧、検索したメモリと出典の確認、Resources の管理、名前付きプロファイルの作成と更新ができます。このスクリーンショットは合成デモデータを使用しています。[Inspector ガイド](docs/memory-web-ui.md)

## メモリの仕組み

OAM は元の会話（**L0**）を保持し、出典に裏付けられた事実（**L1**）を抽出し、関連する事実から根拠のある Insights（**L2**）を作成します。保存済みの**プロファイル（L3）**は、長期的に役立つ個人情報をまとめ、特定の質問への回答を最新に保ちます。文書、コード、画像の **Resources** は独立した証拠として保持し、学習メモリとともに検索できます。

検索の既定モードは **Fast** で、エージェントが使う出典付きコンテキストを返します。Fast、Normal、Deep の既定上限はそれぞれ **8,000**、**16,000**、**24,000** トークンです。API リクエストで `recall_level` が省略された場合のモードは、YAML の `search.default_recall_level` に `fast`、`normal`、`deep` のいずれかを指定して変更できます。リクエストで明示したモードが優先されます。

[メモリと検索の設計](docs/indexing-retrieval.md) · [アーキテクチャ](docs/architecture.md) · [設定](configs/README.md)

## v0.3.1

v0.3.1 では文書コレクション、より多くの Resource 形式と出典、メモリ、Insight、文書の専用 Inspector ビューが追加されます。DSH と OpenClaw は、完了したユーザーターンと一緒に最終応答を保存し、条件を満たすスケジュール実行の出力を独立した Evidence Resource として保存できます。

アップグレードと検証範囲は[リリースノート](docs/releases/0.3.1.md)を参照してください。[DSH と OpenClaw の 0.3.2 プラグイン](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)は別途リリースされています。

## ドキュメントと開発

[英語のドキュメント](docs/README.md)と[簡体字中国語のドキュメント](docs/zh/README.md)を参照できます。

| 目的 | ガイド |
| --- | --- |
| OAM のデプロイ・アップグレード | [Docker Compose](deploy/README.md) |
| HTTP での保存と検索 | [クイックスタート](docs/quickstart.md) · [API リファレンス](docs/api.md) |
| エージェントにメモリを追加 | [連携例（英語）](examples/README.md) |
| プロバイダー設定とサービス運用 | [運用](docs/operations.md) |
| 検証済みの動作と制約の確認 | [受け入れ要件](docs/acceptance.md) · [リリースノート](docs/releases/0.3.1.md) |
| ビルド・テスト・開発への参加 | [貢献ガイド](CONTRIBUTING.md) · [リリース手順](docs/releasing.md) |

今後は、導入体験の改善、インデックス作成と回答コンテキストのトークン削減、Resources の共有所有権に取り組む予定です。Python SDK、ホスティングサービス、データベースの高可用性、OIDC/LDAP 対応は今後の対象です。設定や検索に関するフィードバックは [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1) で共有してください。

## 謝辞

OAM は、[Hindsight](https://github.com/vectorize-io/hindsight)、[OpenViking](https://github.com/volcengine/OpenViking)、[Mem0](https://github.com/mem0ai/mem0)、[MemOS](https://github.com/MemTensor/MemOS)、[TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory)、[gbrain](https://github.com/garrytan/gbrain) のオープンソースの取り組みを参考にしています。[LongMemEval](https://github.com/xiaowu0162/LongMemEval) と [BEAM](https://github.com/mohammadtavakoli78/BEAM) の著者および貢献者の皆様にも感謝します。[謝辞の全文](ACKNOWLEDGMENTS.md)と[サードパーティに関する表示](THIRD_PARTY.md)を参照してください。

## ライセンス

[Apache License 2.0](LICENSE)。
