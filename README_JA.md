# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[OAM をインストール](#oam-をインストールする) · [クイックスタート](#クイックスタート) · [性能](#パフォーマンスと精度) · [エージェント連携](#エージェントを接続する) · [ドキュメント](docs/README.md) · [リリース](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）は、セルフホストできる AI エージェント向けのオープンソースのメモリエンジンです。エージェントを使う中で役立つ事実や好みを学習し、外部の知識リソースとして登録した文書から関連情報を取り出し、見返したり再利用したりしやすい洞察やプロファイルを作成します。

## OAM とは

- **OAM はクラウドサービスを販売していません。** 個人用エージェントなら、内蔵の VLM 埋め込みモデルとデータベースを使って、手元のマシンで OAM を運用できます。商用のマルチノード構成では、外部の埋め込みサービスとデータベースを使えます。データとモデルは自分で管理できます。
- **高精度で速く、コストも抑えられます。** LongMemEval S では、1 問あたりの検索コンテキストを 8,000 トークンに制限し、メモリの抽出に DeepSeek 4.1 Flash、回答と判定に MiniMax M3.1 Flash を使い、95.2%（476/500 問）に正答しました。OAM は実用性を重視しています。たとえば、日々の利用とベンチマーク評価を踏まえ、コンテキストを小さく保ち、検索を速くするために、因果リンクは既定でオフにしています。
- **さまざまな文書に対応。** 幅広い形式の文書を知識リソースとして利用できます。
- **オープン。** ソースコードは MIT ライセンスで公開しています。

## OAM を作り始めた理由

子どもの頃、『ドラえもん』を見るのが大好きでした。今は、AI があれば、一人ひとりが自分のドラえもんを作れるかもしれないと思っています。私のドラえもんには、長く覚えておく価値のあることを見分けてほしいです。私のことをよく理解して、思いがけない形で役に立つリマインダーをくれたらうれしいです。今はデジタルの相棒ですが、いつかは体を持つ日も来るかもしれません。

2026 年 3 月、OpenClaw を個人用のエージェントとして使い始めました。最初は OpenClaw 標準のメモリ機能を使い、その後 TencentDB Agent Memory、OpenViking、Mem0、Hindsight を試しました。仕組みをもっと知りたくなり、これらのプロジェクトで Issue を立てたり、プルリクエストを送ったりしました。

2026 年 8 月から 9 月にかけて、1 か月間、余暇を使って Hindsight、Mem0、OpenViking を比較しました。小規模な評価でしたが、どのシステムもできるだけ公平に試すよう心がけました。Hindsight の検索精度には驚きました。OpenViking やほかのエージェント向けメモリシステムの設計にも感心しました。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

この評価をきっかけに OAM を作り始めました。2026 年 9 月に OpenClaw で OAM を毎日使うようになり、その後、使うエージェントを DeepSeek Harness に切り替えました。OAM の記憶やエンティティ、洞察を読み返していると、自分でも気づいていなかった一面が見えてくることがあります。抽出された事実を見ていると、一つの記録に出来事とその理由がすでに含まれていることが多いので、因果リンクは既定でオフにしています。

エージェントとそのメモリの役割の境界を意識しています。OAM は根拠やエンティティを検索し、洞察やプロファイルを生成します。もう一度検索するかどうかはエージェントが決めます。最初の検索で肝心の「なぜ」が分からなければ、エージェントは ReAct ループの中で何を知る必要があるかを判断し、問いを絞ってもう一度メモリを検索できます。

## ちょっと待って、何を売ってるの？

何も売っていません。自分のエージェントでできる限り優れたメモリプラグインを使いたくて、OAM を作りました。OpenClaw 標準のメモリ機能、Hindsight、OpenViking、Mem0、TencentDB Agent Memory を使い、ほかのエージェント向けメモリプロジェクトのドキュメントも読みました。これらのプロジェクトや gbrain から多くを学びました。試したシステムの中に、私のニーズを満たすものはありませんでした。

私が欲しかったのは、記憶をすばやく検索でき、自分で運用できる、完全にオープンソースのメモリエンジンです。だから Open Agent Memory と名付けました。私が OAM をあなたの望まない方向に進めたら、フォークして、自分が欲しいバージョンを自分の名前とブランドで公開できます。

## パフォーマンスと精度

![LongMemEval S の正答率とコンテキスト量、BEAM-10M の評価点と合格数、ViDoRe V3 Finance English の PDF 検索スコアと検索時間の 95 パーセンタイル](docs/assets/memory-performance.svg)

評価コストを抑えるため、LongMemEval S と BEAM-10M では、メモリの抽出に DeepSeek Flash を、回答と判定に MiniMax M3.1 Flash を使いました。

### LongMemEval S (LME-500)

OAM は **8,000 トークンの上限**で **476/500 問（95.2%）** に正答しました。OAM の Fast 全文検索（FTS）と BM25 の評価で保存済みコンテキストは平均 **7,990** トークン、Hindsight の公開結果 **473/500（94.6%）** では **43,125** トークンでした。OAM の 18k Normal FTS 評価は **478/500（95.6%）** でした。8k の評価はアダプター経由で既存の L1 インデックスを再利用し、平均コンテキストは 18k の評価より **29.8% 少なく**なりました。[LME-500 の評価方法と結果](docs/benchmarks/lme500-20261122.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

検索コンテキストの上限を **12,000 トークン**とした評価で、OAM の通常の Normal 検索の平均評価点は **84.49%**、合格数は **178/200 問**でした。1,000 万トークン規模の会話 10 件にわたる全 200 問が対象です。[BEAM-10M の評価方法と結果](docs/benchmarks/beam10m-20261127.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

Past.dev が GPT-5.6 Luna を使って公表した平均評価点は **85.03%** です。検索結果を同じ条件で比較するため、全 200 問を再評価しました。双方に同じプロンプト、採点ルール、12,000 トークンの上限を適用し、回答と採点には MiniMax M3.1 Flash の適応モードを使いました。OAM の実験版 Normal 検索は **85.49%（180/200 問合格）**、同じ上限を適用した Past.dev の保存済み検索結果は **80.54%（172/200 問合格）** でした。OAM が **4.95 ポイント**上回り、平均コンテキスト長はそれぞれ **11,973** トークンと **10,142** トークンでした。 [Past.dev のランキング](https://past.dev/benchmarks/beam) · [OAMB の比較方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [条件をそろえた再評価の詳細](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

PDF の **2,942 ページ**を対象に **309 クエリ**を評価したところ、OAM は **nDCG@10 で 74.77%**、**Recall@10 で 79.10%** を記録しました。Hindsight の公開 PDF スコアはそれぞれ **74.78%**、**78.56%** でした。検索時間の 95 パーセンタイルは OAM が **4.63 秒**、Hindsight が **6.21 秒**でした。[ViDoRe の PDF 評価結果と方法](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日付別記録](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## OAM をインストールする

ローカル環境に新規インストールする場合は、このチェックアウトから OAM をビルドします。この構成は v0.3.2 で提供予定です。Docker はお使いのコンピューターのループバックインターフェースに OAM のポートを公開します。エージェントを接続する際は、`dsh-personal` などのユーザー ID を指定してください。そのユーザーの会話または Resource を初めて保存すると、OAM がコレクションを作成します。API 認証を使わない場合は、信頼できるマシンで運用し、公開ポートをループバックに限定してください。

### Docker イメージの種類

| イメージ | PostgreSQL | セマンティック埋め込み | 既定の API 認証 | セットアップ |
| --- | --- | --- | --- | --- |
| `open-agent-memory-standalone` | pgvector を含む PostgreSQL を同梱 | 同梱の EmbeddingGemma 2 または外部エンドポイント | 新規インストール時は認証なし | [以下の手順でビルドして起動](#1-設定を準備する) |
| `open-agent-memory` | pgvector を含む PostgreSQL を別途用意 | 別途設定した埋め込みサービス | ユーザーごとの API キー | [Docker Compose](deploy/README.md#1-prepare-configuration) |

### 1. 設定を準備する

このガイドを含むソースのルートから設定テンプレートをコピーし、テキストと画像の入力に対応する生成エンドポイントの URL、モデル、キーを設定します。同梱のモデルで埋め込みをローカル処理できます。独自の埋め込みエンドポイントを使う場合は、[スタンドアロン版のデプロイガイド](deploy/README.md#5-run-the-standalone-image)を参照してください。

```bash
cp deploy/standalone/.env.example deploy/standalone/.env
```

ローカル利用では `OAM_ROOT_API_KEY` を未設定のままにします。共有 Bearer トークンを使う場合は、新しいデータベースを初期化する前に、安全に生成したランダムな値を設定し、各クライアントでも同じトークンを使ってください。モデルプロバイダーが要求する API キーは引き続き必要です。インデックス作成にはプロバイダーの利用料金がかかる場合があります。

### 2. OAM を起動する

チェックアウトのルートディレクトリで、以下のコマンドを実行します。

```bash
docker build --target runtime -t open-agent-memory:local .
docker build --build-arg OAM_IMAGE=open-agent-memory:local -f deploy/standalone/Dockerfile -t open-agent-memory-standalone:local .
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file deploy/standalone/.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql open-agent-memory-standalone:local
```

`docker ps` で `oam` の状態が healthy になったら、次に進みます。メモリは `oam-data` ボリュームに保存されます。

## クイックスタート

### 1. ユーザー ID を選ぶ

最初のコレクションには `dsh-personal` を使います。同じメモリを参照するセッションやクライアントには、同じアドレスと ID を設定します。

### 2. DSH プラグインをインストールする

DeepSeek Harness（DSH）のプラグインマネージャーで、このチェックアウトにあるローカルの `integrations/dsh` フォルダーをインストールし、プライベートプロファイルで有効にします。DSH を実行するホストに以下の環境変数を設定します。共有キー認証を有効にした場合は、`OAM_DSH_API_KEY` にもそのキーを設定してください。設定後にプロファイルを再起動します。 [DSH の接続設定](integrations/dsh/README.md#connect-to-an-existing-oam-server)

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

DSH のチャットモデルは DSH 側で選びます。中国本土で使う場合は、**Settings → Models** の **DeepSeek API** カードに DeepSeek API キーを入力できます。

### 3. メモリの保存と検索を試す

DSH に「食事はベジタリアン料理が好きで、旅行では鉄道を使うのが好きだと覚えておいて」と伝えます。そのターンが終わったら、バッチ処理に約 3 分、さらにインデックス作成に必要な時間を待ちます。**新しいチャット**を開き、「私の食事と旅行の好みは何ですか？」と尋ねます。両方の好みと先ほどの会話への引用があることを確認します。元の会話を読むには、[Memory Inspector](http://127.0.0.1:17333/ui/) で `dsh-personal` コレクションを選びます。[HTTP の例](docs/quickstart.md)を実行することもできます。

## 公開済みの 0.3.1 イメージとプラグイン

公開済みの `oam-standalone:0.3.1` イメージと DSH プラグイン 0.3.2 を使う場合は、以下の手順でユーザーキーを設定します。

### 公開済みイメージの設定を準備する

Docker とエージェントを実行するコンピューターで、以下の設定を非公開ディレクトリ内の `oam.env` に保存します。`OAM_ROOT_API_KEY` は `openssl rand -hex 24` で生成します。中国本土で使う場合は、両方のプロバイダーキー欄に Tencent TokenHub の API キーを入力します。[Tencent のモデルカタログ](https://cloud.tencent.com/document/product/1823/130051)

```dotenv
OAM_ROOT_API_KEY=your-generated-administrator-key
VLM_BASE_URL=https://tokenhub.tencentmaas.com/v1
VLM_MODEL=deepseek/deepseek-flash
VLM_API_KEY=your-tokenhub-key
OAM_EMBEDDING_URL=https://tokenhub.tencentmaas.com/v1
OAM_EMBEDDING_MODEL=kinfra-text-embedding-0.6b
OAM_EMBEDDING_KEY=your-tokenhub-key
```

Tencent Cloud International（シンガポール）を使う場合は、両方の URL を `https://tokenhub-intl.tencentcloudmaas.com/v1` に変更し、シンガポールの API キーを使います。テキストと画像の入力に対応する生成モデルと、1,024 次元の埋め込み用に、独自の OpenAI 互換エンドポイントを指定することもできます。[国際版のエンドポイント](https://www.tencentcloud.com/document/product/1300/78941) · [モデル設定](docs/operations.md#1-configuration)

### 公開済みイメージを起動する

Bash で以下のダウンロード経路から一つを選びます。DSH プラグインの手順でも同じシェルを使います。

**中国本土** · [Docker Proxy](https://dockerproxy.net/docs) · [npmmirror](https://npmmirror.com/)

```bash
OAM_IMAGE=ghcr.dockerproxy.net/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmmirror.com
```

イメージのダウンロードがタイムアウトする場合は、`OAM_IMAGE=ghcr.1ms.run/rocke2020/oam-standalone:0.3.1` に変更してもう一度試してください。[1ms ミラー](https://1ms.run/guide/temp)

**グローバル**

```bash
OAM_IMAGE=ghcr.io/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmjs.org
```

`oam.env` のあるディレクトリから、以下のコマンドでイメージの取得とサービスの起動をまとめて行います。

```bash
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file oam.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql "${OAM_IMAGE}@sha256:319969d5f90fd1b37155f7e6d6ba0a19ef6c25db08205a947216db820e1ea261"
```

`docker ps` で `oam` の状態が healthy になったら、[ユーザーキーを作成する](#ユーザーキーを作成する)に進みます。メモリは `oam-data` ボリュームに保存されます。インデックス作成には設定したモデルを使うため、プロバイダーの利用料金がかかる場合があります。

### ユーザーキーを作成する

OAM の状態が healthy になったら、同じディレクトリで Bash、`curl`、Node.js を使い、以下を一度実行します。`dsh-personal` ユーザーを作成し、そのキーを後から起動する際に使えるよう非公開ファイルに保存します。

```bash
(
  set -euo pipefail
  umask 077
  test ! -e dsh.env || exit 0
  url=http://127.0.0.1:17333
  admin=$(sed -n 's/^OAM_ROOT_API_KEY=//p' oam.env)
  key=$(curl -fsS "$url/v1/users" -H "Authorization: Bearer $admin" \
    -H 'Content-Type: application/json' -d '{"user_id":"dsh-personal"}' |
    node -p 'JSON.parse(require("node:fs").readFileSync(0, "utf8")).secret.trim()')
  test -n "$key"
  printf 'export OAM_DSH_URL=%s\nexport OAM_DSH_USER_ID=dsh-personal\nexport OAM_DSH_API_KEY=%s\n' "$url" "$key" > dsh.env
)
```

### 公開済みの DSH プラグインをインストールする

プライベートな DeepSeek Harness（DSH）Web プロファイルにプラグインを追加します。`pnpm` が必要な場合は、先に `npm install -g pnpm@10 --registry="$OAM_NPM_REGISTRY"` を実行します。このプロファイルがすでに実行中なら停止し、同じシェルから起動し直します。

```bash
dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.3.2 --registry="$OAM_NPM_REGISTRY"
. ./dsh.env
dsh web
```

次回以降も、DSH を起動する前に `dsh.env` を読み込みます。DSH をサービスとして実行する場合は、このファイルにある 3 つの変数をサービスに設定し、再起動します。

DSH のチャットモデルは DSH 側で選びます。中国本土で使う場合は、**Settings → Models** の **DeepSeek API** カードに DeepSeek API キーを入力できます。

## エージェントを接続する

起動済みの OAM のアドレスに、同じユーザー ID でクライアントを接続します。ソースから新たにローカルインストールした場合は、以下のソース版プラグインを使います。共有 Bearer トークンを有効にした場合は、その値をクライアントの API キーとして設定します。すでにユーザーキー方式で運用している場合は、該当ユーザーのキーを使います。新しいチャットで、エージェントに旅行と食事の好みを思い出すよう尋ねてください。

| エージェントまたはアプリケーション | 連携方法 |
| --- | --- |
| Claude Code または Cursor | [MCP サーバーとクライアントの設定](integrations/mcp/README.md#source-installation)、Node.js 22+ |
| OpenClaw | [プラグインのインストール](integrations/openclaw/README.md#source-installation)、自動検索と対象データの自動保存に対応 |
| DeepSeek Harness（DSH） | [プラグインをインストール](#2-dsh-プラグインをインストールする) |
| 独自アプリケーション | [コピーして使える HTTP の例](docs/quickstart.md)と [API リファレンス](docs/api.md) |

ソースからビルドし、DSH Web からローカル埋め込みを使う OAM を起動する場合は、[DSH の個人用セットアップガイド](integrations/dsh/README.md#personal-setup-in-dsh-web)を参照してください。

## エージェントの記憶を確認する

![検索した証拠と元の出典を表示する Memory Inspector](docs/assets/inspect-memory.png)

Inspector では、保存した出典の閲覧、検索したメモリと出典の確認、Resources の管理、名前付きプロファイルの作成と更新ができます。このスクリーンショットは合成デモデータを使用しています。[Inspector ガイド](docs/memory-web-ui.md)

## メモリの仕組み

OAM は元の会話（**L0**）を保持し、出典に裏付けられた事実（**L1**）を抽出し、関連する事実から根拠のある Insights（**L2**）を作成します。保存済みの **プロファイル（L3）** は、長期的に役立つ個人情報をまとめ、特定の質問への回答を最新に保ちます。文書、コード、画像の **Resources** は独立した証拠として保持し、学習メモリとともに検索できます。

検索の既定モードは **Fast** で、エージェントが使う出典付きコンテキストを返します。Fast、Normal、Deep の既定上限はそれぞれ **8,000**、**16,000**、**24,000** トークンです。API リクエストで `recall_level` が省略された場合のモードは、YAML の `search.default_recall_level` に `fast`、`normal`、`deep` のいずれかを指定して変更できます。リクエストで明示したモードが優先されます。

[メモリと検索の設計](docs/indexing-retrieval.md) · [アーキテクチャ](docs/architecture.md) · [設定](configs/README.md)

## v0.3.2

v0.3.2 では Inspector の出典ナビゲーションと検索結果の再表示が改善され、ページごとの Markdown を表示する PDF リーダーと、タイムスタンプ付きの音声エビデンスが追加されます。スタンドアロン Docker イメージには PostgreSQL とローカルのテキスト・画像埋め込みが同梱されています。

アップグレードと検証範囲は[リリースノート](docs/releases/0.3.2.md)を参照してください。[DSH と OpenClaw の 0.3.2 プラグイン](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)は別途リリースされています。

## ドキュメントと開発

[英語のドキュメント](docs/README.md)と[簡体字中国語のドキュメント](docs/zh/README.md)を参照できます。

| 目的 | ガイド |
| --- | --- |
| OAM のデプロイ・アップグレード | [Docker Compose](deploy/README.md) |
| HTTP での保存と検索 | [クイックスタート](docs/quickstart.md) · [API リファレンス](docs/api.md) |
| エージェントにメモリを追加 | [連携例（英語）](examples/README.md) |
| プロバイダー設定とサービス運用 | [運用](docs/operations.md) |
| 検証済みの動作と制約の確認 | [受け入れ要件](docs/acceptance.md) · [リリースノート](docs/releases/0.3.2.md) |
| ビルド・テスト・開発への参加 | [貢献ガイド](CONTRIBUTING.md) · [リリース手順](docs/releasing.md) |

今後は、導入体験の改善、インデックス作成と回答コンテキストのトークン削減、Resources の共有所有権に取り組む予定です。Python SDK、ホスティングサービス、データベースの高可用性、OIDC/LDAP 対応は今後の対象です。設定や検索に関するフィードバックは [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1) で共有してください。

## 謝辞

OAM は、[Hindsight](https://github.com/vectorize-io/hindsight)、[OpenViking](https://github.com/volcengine/OpenViking)、[Mem0](https://github.com/mem0ai/mem0)、[MemOS](https://github.com/MemTensor/MemOS)、[TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory)、[gbrain](https://github.com/garrytan/gbrain) のオープンソースの取り組みを参考にしています。[LongMemEval](https://github.com/xiaowu0162/LongMemEval) と [BEAM](https://github.com/mohammadtavakoli78/BEAM) の著者および貢献者の皆様にも感謝します。[謝辞の全文](ACKNOWLEDGMENTS.md)と[サードパーティに関する表示](THIRD_PARTY.md)を参照してください。

## ライセンス

[MIT License](LICENSE)。
