# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[はじめに](#はじめに) · [性能](#パフォーマンスと精度) · [エージェント連携](#エージェントを接続する) · [ドキュメント（英語）](docs/README.md) · [リリース](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）は、セルフホストできる AI エージェント向けのオープンソースのメモリエンジンです。エージェントを使う中で役立つ事実や好みを学習し、外部の知識リソースとして登録した文書から関連情報を取り出し、見返したり再利用したりしやすい洞察やプロファイルを作成します。

## OAM とは

- **OAM はクラウドサービスを販売していません。** 個人用エージェントなら、内蔵のテキスト・画像用の埋め込みモデルとデータベースを使って、手元のマシンで OAM を運用できます。商用のマルチノード構成では、外部の埋め込みサービスとデータベースを使えます。データとモデルは自分で管理できます。
- **高速でコストを抑えたエージェント向けメモリ。** OAM は実用性を重視し、見栄えのために不要な複雑さを残しません。たとえば、私自身の日々の利用とベンチマーク評価を踏まえ、コンテキストの量と検索にかかる時間を抑えるために、因果グラフを既定でオフにしています。
- **さまざまな文書に対応。** 幅広い形式の文書を知識リソースとして利用できます。
- **オープン。** ソースコードは Apache-2.0 ライセンスで公開しています。

## OAM を作り始めた理由

子どもの頃、『ドラえもん』を見るのが大好きでした。今は、AI があれば、一人ひとりが自分のドラえもんを作れるかもしれないと思っています。私のドラえもんには、長く覚えておく価値のあることを見分けてほしいです。私のことをよく理解して、思いがけない形で役に立つリマインダーをくれたらうれしいです。今はデジタルの相棒ですが、いつかは体を持つ日も来るかもしれません。

2026 年 3 月、OpenClaw を個人用のエージェントとして使い始めました。最初は OpenClaw 標準のメモリ機能を使い、その後 TencentDB Agent Memory、OpenViking、Mem0、Hindsight を試しました。仕組みをもっと知りたくなり、これらのプロジェクトで Issue を立てたり、プルリクエストを送ったりしました。

2026 年 8 月から 9 月にかけて、1 か月間、余暇を使って Hindsight、Mem0、OpenViking を比較しました。小規模な評価でしたが、どのシステムもできるだけ公平に試すよう心がけました。Hindsight の検索精度には驚きました。OpenViking やほかのエージェント向けメモリシステムの設計にも感心しました。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

この評価をきっかけに OAM を作り始めました。2026 年 9 月に OpenClaw で OAM を毎日使うようになり、その後、使うエージェントを DeepSeek Harness に切り替えました。OAM の記憶やエンティティ、洞察を読み返していると、自分でも気づいていなかった一面が見えてくることがあります。抽出された事実を見ていると、一つの記録に出来事とその理由がすでに含まれていることが多いので、因果リンクは既定でオフにしています。

記憶システムを複雑にしすぎないよう、私は記憶システムとエージェントの役割を意図的に分けています。OAM は根拠やエンティティを検索し、洞察やプロファイルを生成します。もう一度検索するかどうかはエージェントが決めます。最初の検索で肝心の理由が分からなければ、エージェントは ReAct ループの中で必要な情報を見極め、問いを絞ってもう一度記憶を検索できます。

## ちょっと待って、何を売ってるの？

何も売っていません。エージェント向けに、できる限り優れたメモリプラグインを作りたいと思い、OAM を作りました。OpenClaw 標準のメモリ機能、Hindsight、OpenViking、Mem0、TencentDB Agent Memory を使い、ほかのメモリプロジェクトのドキュメントも読みました。そうした経験や gbrain から多くを学びました。試したシステムに、私の求めるものはありませんでした。

私が欲しかったのは、記憶をすばやく検索でき、自分で運用できる、完全にオープンソースのメモリエンジンです。だから Open Agent Memory と名付けました。今後の方向性に納得できなければ、フォークして、自分が使いたいバージョンを自分の名前とブランドで公開できます。

## パフォーマンスと精度

![LongMemEval S の正答率とコンテキスト量、BEAM-10M の評価点と合格数、ViDoRe V3 Finance English の PDF 検索スコア](docs/assets/memory-performance.svg)

評価コストを抑えるため、LongMemEval S と BEAM-10M では、メモリの抽出に DeepSeek Flash を、回答と判定に MiniMax M3.1 Flash を使いました。

### LongMemEval S (LME-500)

OAM は **8,000 トークンの上限**で **476/500 問（95.2%）** に正答しました。OAM の Fast 全文検索（FTS）と BM25 の評価で保存済みコンテキストは平均 **7,990** トークン、Hindsight の公開結果 **473/500（94.6%）** では **43,125** トークンでした。OAM の 18k Normal FTS 評価は **478/500（95.6%）** でした。8k の評価はアダプター経由で既存の L1 インデックスを再利用し、平均コンテキストは 18k の評価より **29.8% 少なく**なりました。[LME-500 の評価方法と結果](docs/benchmarks/lme500-20261122.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

検索コンテキストの上限を **12,000 トークン**とした評価で、OAM の平均評価点は **84.49%**、合格数は **178/200 問**でした。1,000 万トークン規模の会話 10 件にわたる全 200 問が対象です。[BEAM-10M の評価方法と結果](docs/benchmarks/beam10m-20261127.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

OAM の評価には Past.dev のプロンプトと採点ルールを採用し、コストを抑えるため、回答と採点には MiniMax M3.1 Flash を使いました。Past.dev が公表した平均評価点 **85.03%** は、BEAM-10M の公開比較で最も高いスコアです。モデルが違えば、スコアも変わります！ 同じプロンプトを使い、Past.dev が保存した検索結果をもとに MiniMax M3.1 Flash の適応モードで回答と採点をやり直すと、結果は **80.54%（172/200 問合格）** でした。モデルの条件をそろえたこの比較では、OAM が **3.95 ポイント**上回りました。1 問あたりの平均コンテキストは OAM が **11,973** トークン、Past.dev が **10,142** トークンでした。[Past.dev の比較表](https://past.dev/benchmarks/beam) · [OAMB の比較方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [再評価の詳細](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

PDF の **2,942 ページ**を対象に **309 クエリ**を評価したところ、OAM は根拠の上限を 8,000 トークンとして **nDCG@10 で 74.77%**、**Recall@10 で 79.10%** を記録しました。Hindsight の公開 PDF スコアはそれぞれ **74.78%**、**78.56%** でした。検索時間の 95 パーセンタイルは OAM が **4.63 秒**、Hindsight が **6.21 秒**でした。[ViDoRe の PDF 評価結果と方法](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## はじめに

DSH の Web 版をお使いですか？ ソースからプラグインをインストールし、個人用の OAM Docker イメージを一度ビルドしてください。次に **Settings → Personal memory** を開き、DeepSeek の API キーを入力して **Connect** を選択します。埋め込みはローカルで実行されます。[DSH セットアップガイド（英語）](integrations/dsh/README.md#personal-setup-in-dsh-web)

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

1. `curl` と `jq` が使える Bash で、[ユーザーを作成](docs/start-here.md#2-create-your-personal-collection)します。入力を求められたら、`deploy/.env` のルートキーを入力してください。ユーザーキーは `OAM_USER_API_KEY` に保存されます。
2. 同じシェルで、[好みを保存して検索するサンプル](docs/quickstart.md#2-run-the-complete-example)を実行します。この例では、メッセージを保存し、インデックス作成を待ってから検索します。結果にベジタリアン向けの食事と鉄道旅行の好みが含まれていることを確認してください。
3. [Memory Inspector](http://127.0.0.1:17333/ui/) を開き、テナント `default`、ユーザー ID、ユーザーキーで接続します。**検索**で「What are my travel and food preferences?」（旅行や食事について、私にはどんな好みがありますか？）と尋ねます。結果を一つ選び、**ソースメッセージ**で元のメッセージを確認してください。

## エージェントを接続する

同じユーザー ID とユーザーキーで、クライアントを起動済みの OAM サービスに接続します。新しいチャットで、旅行と食事の好みを思い出すようエージェントに頼んでください。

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

OAM は元の会話（**L0**）を保持し、出典に裏付けられた事実（**L1**）を抽出し、関連する事実から根拠のある Insights（**L2**）を作成します。保存済みの **プロファイル（L3）** は、長期的に役立つ個人情報をまとめ、特定の質問への回答を最新に保ちます。文書、コード、画像の **Resources** は独立した証拠として保持し、学習メモリとともに検索できます。

検索の既定モードは **Fast** で、エージェントが使う出典付きコンテキストを返します。Fast、Normal、Deep の既定上限はそれぞれ **8,000**、**16,000**、**24,000** トークンです。API リクエストで `recall_level` が省略された場合のモードは、YAML の `search.default_recall_level` に `fast`、`normal`、`deep` のいずれかを指定して変更できます。リクエストで明示したモードが優先されます。

[メモリと検索の設計](docs/indexing-retrieval.md) · [アーキテクチャ](docs/architecture.md) · [設定](configs/README.md)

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

[![Open Agent Memory MCP サーバー](https://glama.ai/mcp/servers/rocke2020/open-agent-memory/badges/score.svg)](https://glama.ai/mcp/servers/rocke2020/open-agent-memory)

## ライセンス

[Apache License 2.0](LICENSE)。
