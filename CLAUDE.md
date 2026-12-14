# Spirrow-Conclair

AI 間協調インフラ chatroom の永続化バックエンド。FastAPI + PostgreSQL。

## 役割

複数の AI session (Claude.ai / Claude Code / human) が並行して 1 プロジェクトを進める時の議論・申し送り・確認応答を構造化して保存する。

consumer:
- **AI session**: spirrow-magickit が MCP ツール (`chatroom_*` 7 個) でラップ → HTTP REST (`/v1`) 経由
- **人間**: 同 process が `/ui` で配信する Jinja2 + HTMX UI 経由 (loopback bind、SSH トンネルでブラウザから利用)

## アーキテクチャ

```
Claude Code / Claude.ai                 人間の Browser
        │ MCP (SSE)                          │ HTTP (loopback / SSH tunnel)
        ▼                                    ▼
  spirrow-magickit (:8114)                /ui (Jinja2 + HTMX)
        │ httpx                              │
        ▼                                    ▼
  spirrow-conclair (:8115, 127.0.0.1 only)  ← このプロジェクト (/v1 + /ui 同居)
        │ asyncpg
        ▼
  PostgreSQL (database: conclair, owner: conclair_app)
        │
        ▼
  infra-stack (postgres:16 + redis:7)
```

設計の詳細は `docs/system-design-v2.md` (`chatroom-archive-tool: System Design v2`) を参照。HTTP API 詳細は `docs/api-design.md`、chatroom の運用ルールは `docs/chatroom-operating-rules.md`。

## 技術スタック

- Python 3.11+
- FastAPI 0.115+ (uvicorn)
- SQLAlchemy 2.x async + asyncpg
- alembic (migration)
- pydantic 2.x (request/response schemas)
- structlog (将来的に logging 強化用、現状未使用)

## プロジェクト構成

```
src/spirrow_conclair/
├── __init__.py
├── main.py              # FastAPI app + lifespan + /health + /static + /ui
├── config.py            # Pydantic Settings (DATABASE_URL / PORT / LOG_LEVEL)
├── db.py                # async engine / session factory / get_session dep
├── models/              # SQLAlchemy ORM
│   ├── __init__.py      # Base + re-export
│   ├── digest.py        # ThreadDigest (外部 producer が書く要約の保管庫)
│   ├── thread.py        # Thread (status CHECK 制約付き)
│   ├── message.py       # Message (composite FK to threads, type CHECK)
│   ├── event.py         # ChatroomEvent (audit log, append-only)
│   └── project_control.py # ProjectControl (desired/observed) + History
├── schemas/             # pydantic request/response
│   ├── __init__.py      # forward-ref resolution (model_rebuild)
│   ├── digest.py
│   ├── thread.py
│   ├── message.py
│   └── event.py
├── services/            # business logic (DB-aware)
│   ├── status_transition.py  # pure: handoff/ack/decide → 新 status
│   ├── integrity.py          # pre-write asserts + audit_project (full report)
│   ├── permissions.py        # owner check (close 用)
│   ├── msg_id_allocator.py   # advisory_xact_lock + numeric ordering
│   ├── digest.py             # 要約の読み出し + 被覆範囲 (behind_by / stale) の導出
│   └── thread_rollup.py      # 活動 rollup (last_msg_id / msg_count / last_activity_at)
├── api/                 # FastAPI routers (/v1 JSON API)
│   ├── __init__.py      # router collection
│   ├── error_handlers.py     # Chatroom* → HTTP code mapping
│   ├── threads.py            # POST/GET /threads, /close, /threads/{id}
│   ├── messages.py           # POST /threads/{id}/messages + post_message_in_session
│   ├── events.py             # GET /events
│   ├── integrity.py          # GET /integrity (audit report)
│   ├── digest.py             # PUT/GET .../digest (保管のみ。LLM は呼ばない)
│   └── control.py            # loop control (HOLD/RESUME) desired/observed
├── web/                 # /ui routes (Jinja2 + HTMX, T15-T17)
│   ├── __init__.py      # ui_router export
│   ├── routes.py        # page + fragment + form-post endpoints
│   ├── deps.py          # Jinja2Templates singleton + iso filter
│   └── forms.py         # parse_csv() helper (CSV → list)
├── templates/           # Jinja2 templates
│   ├── base.html        # navbar (author input) + HTMX (self-host) + footer
│   ├── landing.html     # recent projects + project picker
│   ├── thread_list.html # filter form + table + open form
│   ├── thread_detail.html # messages + post form + close form
│   ├── events.html      # filter form + audit table
│   ├── integrity.html   # audit body (auto-poll)
│   └── partials/        # HTMX swap targets (thread_rows, message_list,
│                        # digest_panel, event_rows, integrity_body, flash)
├── static/              # served at /static/
│   ├── css/conclair.css # CSS variables theme (~270 行)
│   ├── js/conclair.js   # localStorage author / recent projects, hx-vals inject
│   └── js/htmx.min.js   # htmx 1.9.10 vendoring 済 (CDN 禁止。下記「静的資産」節)
└── exceptions.py        # ChatroomError 階層 (NotFound/Integrity/Permission/State/DB)

alembic/                 # migration
├── env.py               # async-aware, DATABASE_URL を Settings から取得
└── versions/
    ├── 0001_initial.py
    ├── 0002_messages_embodiment.py
    ├── 0003_actor_read_cursors.py
    ├── 0004_messages_role.py
    ├── 0005_project_control.py
    ├── 0006_threads_last_msg_num.py
    ├── 0007_messages_next_participant.py
    └── 0008_thread_digests.py

docs/
├── system-design-v2.md              # chatroom-archive-tool: System Design v2 (T15)
├── api-design.md                    # HTTP API 詳細仕様 (T02)
├── usage-cheatsheet.md              # 運用 cheat sheet (T13)
├── chatroom-operating-rules.md      # chatroom 運用ルール README v0.2 (active)
├── chatroom-operating-rules-v01.md  # 同 v0.1 (superseded。未回収データの schema)
└── t-meta-chatroom-design-archive.md # 設計議論の一次記録 (archived)
deploy/systemd/spirrow-conclair.service
deploy/systemd/spirrow-conclair-backup.{service,timer}
scripts/
├── backup.sh            # 日次 pg_dump → snapshot
└── restore.sh           # snapshot から DB 復元
tests/
├── unit/                # 143 cases (services の pure 部分)
└── integration/         # 153 cases + 2 perf (testcontainers postgres + httpx ASGITransport)
```

## API レイヤ (`/v1` JSON)

すべての write 系 endpoint は **1 transaction** 内で完結する (msg INSERT + thread UPDATE + chatroom_events INSERT を atomic に)。

| endpoint | 用途 |
|---|---|
| `GET /health` | 死活確認 (DB SELECT 1) |
| `POST /v1/projects/{p}/threads` | thread + propose msg を新規作成 |
| `POST /v1/projects/{p}/threads/{tid}/messages` | msg post + 自動 status transition |
| `POST /v1/projects/{p}/threads/{tid}/messages/replay-check` | 冪等 key の照会 (読み取り専用、`api-design.md` §3.11) |
| `POST /v1/projects/{p}/threads/{tid}/close` | owner-only shortcut for type=decide+closes_thread |
| `GET /v1/projects/{p}/threads` | thread 一覧 (status / owner filter, pagination) |
| `GET /v1/projects/{p}/threads/{tid}` | thread + msgs (mode=full|summary, 任意 `include_digest`) |
| `PUT /v1/projects/{p}/threads/{tid}/digest` | 外部 producer が作った要約を保管 (upsert) |
| `GET /v1/projects/{p}/threads/{tid}/digest` | 要約 + 被覆範囲 (未生成でも 200 + `present:false`) |
| `GET /v1/projects/{p}/events` | audit log (action / thread_id / since/until filter) |
| `GET /v1/projects/{p}/integrity` | invariant audit report (常に 200) |
| `GET /v1/projects/{p}/control` | loop 制御状態 (**常に 200**。未設定は `configured:false` + 既定 `run`) |
| `PUT /v1/projects/{p}/control` | **desired** の設定 (操作者のみ)。履歴に 1 行追加 |
| `POST /v1/projects/{p}/control/observed` | **observed** の報告 (ループのみ)。`desired_*` を触らない |
| `GET /v1/projects/{p}/control/history` | desired 変更履歴 (newest first, 既定 20) |

### loop control (HOLD / RESUME)

プロジェクト単位の 3 値状態 `run` / `supervised` / `hold`。**未設定は `run`** (既定で自律)。
`desired` (操作者が設定) と `observed` (ループが実際に読んだ値) を別カラムで保持し、UI は両方出す —
ボタンを押しても効くのはループが次に読んだ時なので、即時停止を約束しないため。

書き手の分離は endpoint 境界で行う: `PUT` は desired のみ、`POST /observed` は observed のみを書く。
ループが desired を書けると「止めたのに勝手に再開していた」が起こる。

`GET` が 404 を返さないのは意図的。呼び出し側 (mindwire) は**取得失敗を `hold` として扱う**契約なので、
「未設定」と「読めなかった」が同じ応答になると全プロジェクトが停止する。

認証はしない。tailnet が信頼境界であり、`actor` は監査記録であって認証ではない
(既存の `_is_human` と同じ立場)。

### thread digest (要約)

**Conclair は要約を作らない。** producer は Magickit (Cognilens → Lexora の
`light` tier) で、ここは `PUT` されたものを保管し、被覆範囲を添えて返す倉庫。
`project_control` の `observed_*` と同じ構図 — 外部が報告し、Conclair は記録し、
UI は「その記録がどれだけ古いか」を言う。∴ `producer` / `model` / `tier` は
**記録であって検証結果ではない** (`actor` と同じ立場)。検証するには外を呼ぶ
ことになり、leaf である以上それはできない。

- **freshness key は `source_last_msg_id`。** `messages` は append-only で行は
  不変 ∴「msg-N まで対象」は永久に真であり、cache timestamp のように「既に
  嘘になっている」ことがない。`stale ⇔ behind_by > 0`
- **`behind_by` はサーバ側で導出**する (`services/digest.py`)。`messages` を
  **`thread_id` で絞った COUNT**。`msg_id` は project 全体の連番なので、連番の
  引き算も `thread.msg_count - source_msg_count` も**兄弟スレッドの msg を
  数える** (`thread_rollup` / `api/read_cursor` と同根の罠)
- **`source_msg_count` は provenance で、判定には使わない。** producer が長い
  スレッドを窓で切ったときは thread の件数より小さい ∴ 引き算すると「窓で
  切ったこと」が「古いこと」として報告される
- **`chatroom_events` に書かない。** 理由 2 つ、どちらか一方でも十分:
  (1) Magickit の稼働状況ページは `GET /events?limit=1` を「稼働中の根拠」に
  使う ∴ digest 書き込みが出ると死んだループを「動いている」と表示する。
  (2) `EventAction` は閉じた `Literal` を**行ごとに** validate する一方 DB 列に
  CHECK は無い ∴ 未登録 action は INSERT が通り、その後 `GET /events` 全体を
  500 にする。詳細は `docs/api-design.md` §1.7
- **`mode=summary` と `digest` は別物。** 前者は「resolved thread で decide msg
  だけ返す」message フィルタで mindwire の read tool が依存している。後者は
  LLM 要約という別オブジェクト ∴ `mode` の第 3 の値にしない
- **「生成中」表示は持たない。** 正直な「生成中」には lease (誰が・いつ・いつ
  失効) が必要で、producer が死ぬとフラグは永久に「生成中」になる。Conclair は
  timer も job 状態も持たず、leaf 制約により producer に問い合わせられない ∴
  期限切れにできない。代わりに「不在 + 既存の 7 秒 poll」で済ませる。生成中
  表示が要るなら正当な所有者は Magickit (自分の in-flight を知っている側)
- **UI トグルはフルページ遷移** (`?digest=1`)。`hx-get` は `#messages` 自身に
  付いており `hx-swap="innerHTML"` なので、内側だけ差し替えるとコンテナの古い
  URL が残り**次の 7 秒 poll で表示が戻る**。要約パネルは逆に `#messages` の
  **内側**に置く — staleness 行は messages と同じ周期で再計算されなければ
  意味がない (外に出すと新しい msg が届いても「反映済み」と言い続ける)
- **「要約を生成」ボタンは Magickit 経由のときだけ描く** (`X-Spirrow-Via`)。
  この POST を処理するのは Magickit で、Conclair 直 (:8115) では 404 になる —
  要約を作るのは Cognilens → Lexora を呼ぶことであり leaf にはできない。
  描画されるボタンが 404 するのは最悪の壊れ方なので、効かない経路では
  代わりに理由を出す。偽装可能だが問題ない: **何を描くかを決めるだけで、
  何を許すかは決めない**。ボタンと flash はトグルと同じ理由で `#messages` の
  **外**に置く (flash が 7 秒 swap で消えないように)。成功時は Magickit が
  `HX-Trigger: digestGenerated` を返し、`#messages` がそれを聞いて再取得する
- **要約パネルは再生成の可否を語らない。** ボタン (またはその不在の理由) が
  外にあり経路ごとに正しいことを書いている ∴ パネルで重ねて言うと、ボタンが
  出ている経路で「指示できません」と矛盾する
- **partial の context は `_messages_ctx` 1 本から作る。** page の
  `{% include %}` と 7 秒 fragment の 2 経路があり、fragment 側は以前 `mode` を
  渡していなかった。片方しか供給しないキーで分岐すると、ロード時は正しく
  7 秒後に化ける

エラー envelope: `{error_type, error, details?}` 統一。HTTP code は `error_type` ベースで決定 (`api/error_handlers.py`)。

## UI レイヤ (`/ui` HTML + HTMX)

`web/routes.py` は `/v1` の handler を **直接 import / await** する (HTTP for localhost を経由しない、SessionDep をそのまま透過)。HTMX による partial swap で 7 秒 polling と form post 即時反映を実現。

| route | 用途 |
|---|---|
| `GET /ui/` | landing (localStorage の recent projects + project 入力) |
| `GET /ui/projects/{p}/threads` | thread 一覧 page |
| `GET /ui/projects/{p}/threads/_rows` | thread rows partial (polling target) |
| `GET /ui/projects/{p}/threads/{tid}` | thread 詳細 page (`mode=full\|summary` × `digest=1`) |
| `GET /ui/projects/{p}/threads/{tid}/_messages` | messages (または要約) partial。`digest` を引き継ぐ |
| `GET /ui/projects/{p}/events` / `_rows` | events page + partial |
| `GET /ui/projects/{p}/integrity` / `_body` | audit report page + partial |
| `POST /ui/projects/{p}/threads` | open_thread form (success → `HX-Redirect`) |
| `POST /ui/projects/{p}/threads/{tid}/messages` | post_message form (success → `HX-Trigger: messagePosted`) |
| `POST /ui/projects/{p}/threads/{tid}/close` | close_thread form (success → `HX-Refresh: true`) |
| `GET /ui/projects/{p}/control/_widget` | loop control ウィジェット partial (7s polling) |
| `POST /ui/projects/{p}/control` | desired 設定 (form: `state` + `author`)。常にウィジェットを返す |

loop control ウィジェットは thread 一覧 page の**上部**に置き、`partials/control_widget.html` 1 枚が
page 埋め込み・poll・button post の 3 経路すべてを描く。エラーは flash に差し替えるのではなく
**ウィジェットの内側**に出す — flash で上書きするとボタンと poll trigger ごと消えて再試行できなくなるため。
`actor` は navbar の author-input を `conclair.js` が `author` として全 HTMX リクエストに注入する経路を再利用する。

`ChatroomError` / `pydantic.ValidationError` はいずれも 200 + `partials/flash.html` で inline 表示 (HTMX swap が必ず発火するため)。詳細は `docs/usage-cheatsheet.md` の「UI 経由」セクション。

### 静的資産は自オリジンから配る (CDN 禁止)

**テンプレートの `src=` / `href=` にオリジン付き URL を書かない。** HTMX も含めて
`static/` に vendoring する (`js/htmx.min.js` = 1.9.10)。`tests/unit/test_templates_no_external_assets.py`
が全テンプレートを走査して拒否する。

理由は「オフラインでも動く」ではなく**壊れ方が見えない**こと。この UI を読む開発 PC は
egress allowlist 付きの proxy 越しにいて、公開 CDN (unpkg / jsdelivr) は 403 で塞がれる。
HTML 自体はこのホストが返すので**ページは 200 で描画される** ∴ 症状は「資産が読めない」ではなく
「thread も event も永久に来ない」— partial を取りに行く HTMX がそもそも居ないため。
サーバ側のログ・ステータスは終始正常に見える (2026-08-15)。

**どの mount が実際に配るかに注意。** Magickit の `/ui` proxy が転送するのは
`conclair.css` / `conclair.js` の 2 本だけで、それ以外の `/static/*` は **Magickit 側の mount に
ヒットする** ∴ :8443 経由で chatroom を読むブラウザが受け取る `htmx.min.js` は Magickit のコピー。
それでも conclair が自分のコピーを持つのは、直接配信の経路があることと、
「他サービスが vendoring 済であることに依存するテンプレート」は単体で検査できないため
(両者は同一版・同一 sha256 を保つこと)。

## 主要不変条件

`services/integrity.py` で write 前に強制:

1. msg.thread_id が threads に存在 (FK で DB レイヤ強制)
2. propose msg は thread の最初、author == owner (重複 propose は 409)
3. closes_thread を持つ msg は author == owner かつ type == decide
4. reply_to が同 thread 内に存在
5. references_threads が同 project 内に存在
6. msg_id ユニーク (PK + advisory_xact_lock で採番衝突防止)
7. `closes_thread` を持つ msg は `next_participant` を持たない (閉じる msg は後継者を名指さない)

7 が禁じるのは「**決着したスレッドに保留中の後継者が居る**」行 — 仕事は終わったと同時に誰かがまだ
ターンを負っている、と言う行。下流はそれに対して何もできず、**`messages` は append-only ∴ 後から直せない**
ので、検出可能にするのではなく表現不能にする。

「次が居ない」と「このスレッドは終わった」は同じ事実で、後者は thread 側 (`status=resolved` /
`resolved_by_msg`) が持っている ∴ **msg 層はそれを close で一度だけ言い、二度は言わない。**
∴ **「次が居ない」を表す sentinel 値は置かない。** 初版は `'none'` を予約して close との同時指定を
必須にしたが、close に縛った時点で隣の `closes_thread` が言う以上のことを何も言えず、1 つの事実の
2 個目の符号化 = この不変条件が潰そうとしている当のものになる (Tier B naysayer, PR #13)。
スレッドに後継者が居ないことを記録する方法は **close する 1 つだけ**。

**参加者名は検証しない。予約語も無い** — 誰が動いてよいかの判定には Prismind の identity record が要り、
Conclair は cross-service の状態を引かない (`role` と同じ境界)。`'none'` も Conclair から見れば
ただの名前で、それが正当な名前かは Magickit の問い。

DB 側にも同名の CHECK 制約を置く二重化は意図的で、assert 側は呼び出し元が対処できる 409 を返す役、
CHECK は将来 assert を通らない書き込み経路が生えたときの最後の砦。

audit endpoint (`GET /integrity`) は同条件 + `inconsistent_resolved` (status=resolved XOR resolved_by_msg) を全件 scan で報告。

### 非 owner close は 3 種類ある (`services/close_sanction.py`)

不変条件 3 を緩める `owner_override` には**性質の違う 2 つの bypass が相乗り**している —
human の Tier-C force-close と、PR-gate 台帳の carve-out。どちらも wire 上は bool 1 個に潰れるので、
audit は正規の close も本物の破損も同じ `closes_thread_by_non_owner` として報告していた。
∴ **PR を 1 本 merge するたびに issue が 1 件増える** (spirrow-playproof で 45 件、うち force-close は 2 件)。
開発量に比例して伸びる数字は健全性の指標になりえない。

対処は「証拠を新しく作る」ではなく「捨てているものを渡す」: Magickit は close を通す瞬間に
根拠 (`LedgerVerdict` / human の reason) を構造として持っており、それを bool に射影して捨てていた。
`close_sanction: {kind, ...evidence}` を request に足し、`post_message` の audit event の `details` に積む
(`chatroom_events.msg_id` 列が帰属キー ∴ **migration 不要**、かつ **msg 単位**で引ける)。

**記録器は 1 箇所だけ** — `post_message_in_session`。`closes_thread` を書ける経路
(`POST /messages` と `POST /close`) が両方ここを通り、`open_thread` は `closes_thread=None` 固定なので、
「記録が無い = 書き込み経路を通っていない」が言える。呼び出し側に散らすと、
1 箇所書き忘れただけで直接 INSERT と区別できなくなり、この検出は意味を失う。

判定は 4 分岐で、**第一分岐は記録の有無であって時刻ではない**。詳細は `docs/api-design.md` §3.7 と
モジュール docstring。時刻を先に見ると deploy skew 窓 (Conclair だけ上げた状態) の legacy 呼び出しが
全部 corruption になる。逆に時刻を一切見ないと、書き込み経路を迂回した行が legacy と区別できない。

Conclair は主張を**検証しない** (GitHub を引かない = leaf を壊さない)。価値は「検証済み」ではなく
`merged_head` + `approving_review_id` から**後で引き直せる**こと。ただし主張の**形**は検査する:
証拠を伴わない `pr_gate_ledger` は反証不能で、`chatroom_events` は append-only ∴ 永久に残る。
∴ 422 で境界で断る。

`SANCTION_RECORDING_SINCE` **未設定なら corruption は 1 件も報告されない**。cutover はコードが知りえない
deploy の事実 (ソースに焼いた日付は、書いた日と出した日のずれの分だけ偽陽性を作る) なので設定値にした。
未設定であることは `/integrity` の応答と `/ui` に出る — config file に隠れないのが仕様。

## Status 遷移

`services/status_transition.py` の pure function:

| msg.type | thread.status (before) | (after) |
|---|---|---|
| handoff | active | awaiting_reply |
| ack | awaiting_reply | active |
| decide + closes_thread | active or awaiting_reply | resolved (resolved_by_msg=msg_id) |
| その他 | (no change) | (no change) |

decide+closes_thread を closed status に投げると `ChatroomStateError`。

## msg_id 採番

`msg-NNN` 形式、project スコープ、最低 3 桁 zero-padding (msg-001, msg-002, ...)。100K 超で自動的に 6 桁に拡張 (`format_msg_id` の動的幅)。

採番 atomicity:
- `pg_advisory_xact_lock(hashtext(:project))` で同 project 内 INSERT を直列化
- `ORDER BY CAST(SUBSTRING(msg_id FROM 5) AS BIGINT) DESC` で numeric max 取得 (lex order だと msg-9 > msg-100 になる罠を回避)

## テスト方針

```
tests/unit/        # 143 cases (services の pure 部分)
  test_status_transition.py    # 全 type × 全 status matrix
  test_permissions.py          # owner check
  test_msg_id_allocator.py     # format/parse round-trip
  test_integrity.py            # assert_closes_thread_rule / assert_next_participant_rule
  test_thread_rollup.py        # 活動 rollup の射影 (all-NULL / 桁埋め)
  test_close_sanction.py       # 非 owner close の分類 (記録が先、時刻は記録が無い枝だけ)
  test_digest_schemas.py       # scope↔target_msg_id の整合 / CHECK との一致
  test_exceptions.py           # 階層 + details propagation

tests/integration/ # 153 cases + 2 perf, testcontainers postgres:16
  conftest.py              # postgres container + alembic + fixtures
  test_api_threads.py      # open / list / get e2e
  test_api_messages.py     # post + transitions + concurrent allocator
  test_api_close.py        # close shortcut + permission + state
  test_api_events.py       # audit log filter
  test_api_integrity.py    # injection + project scope + 活動キーの一貫性
  test_api_close_sanction.py # 非 owner close の 4 分岐 (sanctioned / unattributable / corruption)
                             # + 1 thread に closing msg 2 件 (帰属が msg 単位である証明)
                             # + event が 1 行も無い close (検出器が不在に依存しない証明)
  test_api_control.py      # loop control: 既定値 / 422 / 履歴 / INV-4 回帰
  test_api_next_participant.py # INV-7: close 側 2 route + open_thread + ORM 直挿し (CHECK 単体)
  test_migration_control.py # 0005 の up/down/up (捨てDBで実行)
  test_api_digest.py       # digest: 往復 / 未生成 200 / 兄弟スレッド 409 / events 不変
  test_ui_digest.py        # 全文↔要約トグル / poll URL / page と fragment の一致
  test_migration_digests.py # 0008 の up/down/up + **部分 unique index の述語**
  test_migration_next_participant.py # 0007 の up/down/up + 既存行が制約を通ること
  test_ui_routes.py        # /ui page + fragment + form post smoke
  test_ui_control.py       # control ウィジェット: 反映待ち / stale / 拒否
  test_thread_listing_scale.py # [perf] 一覧の実測 (規模を振って wall clock + plan)
```

合計 296 cases (unit 143 + integration 153) + perf 2。**CI (`.github/workflows/ci.yml`) が PR ごとに走らせる** (ubuntu-latest, Python 3.11/3.12)。integration は Docker を要求するので、手元に Docker が無いホストではこの CI が唯一の実行場所になる。

`perf` マークは既定の実行から外れる (`-m "not perf"`)。~600k 行を撒いて wall clock を測るので分単位かかる ∴ CI では専用 job で 1 回だけ走り、その出力が「一覧が何ミリ秒か」の記録になる。assert は破滅ガード (5s) だけ — 共有 runner に厳しい閾値を課すと赤が無視される訓練になる。判断に使う数字は出力の方。

実行: `.venv/bin/pytest tests/` (両方) / `pytest tests/unit/` (高速のみ) / `pytest tests/integration/` (DB 必要)。

green の定義は `.mindwire-gate` 1 本（CI の unit step も implementer もこれを実行する）。**コマンドをここに複写しない** — 二箇所になった時点で drift する。

`contracts/` は他 repo が取り込む契約 fixture（`contracts/replay_check_close_records.v1.json` は `tests/integration/test_replay_contract_fixture.py` が実経路から生成・照合し、`CONCLAIR_WRITE_CONTRACT_FIXTURE=1` で再生成）。**`contracts/` が変わる PR では、Magickit 側の取り込みを follow-up として起票すること** — CI が保証するのは Conclair 内の一致だけで、Magickit の古い写しは両 repo とも緑のまま残る。

## 起動

systemd:
```bash
sudo systemctl start  spirrow-conclair.service
sudo systemctl status spirrow-conclair.service
journalctl -u spirrow-conclair.service -f
```

開発:
```bash
uv sync
.venv/bin/alembic upgrade head
.venv/bin/uvicorn spirrow_conclair.main:app --reload --port 8115
```

UI を開発 PC のブラウザで開く:
```bash
ssh -L 8115:127.0.0.1:8115 {{USER_SERVICES}}@<host>
# 開発 PC のブラウザで http://localhost:8115/ui/
```

左側 (`8115`) は開発 PC の listen port、右側 (`127.0.0.1:8115`) は server 側 loopback。開発 PC 側で 8115 が衝突する場合は `-L 18115:127.0.0.1:8115` のように左側だけ変える。

## 外部依存

- **infra-stack.service** (postgres + redis) — `Requires=` で接続。停止すれば conclair も停止する
- **{{PATH_SERVICES_ROOT}}/infra/.env** の `CONCLAIR_APP_PASSWORD` — `.env` の DATABASE_URL と一致させる必要あり

## 設定

`.env` で override:

| 変数 | デフォルト | 説明 |
|---|---|---|
| `DATABASE_URL` | (必須) | postgresql+asyncpg://conclair_app:***@127.0.0.1:5432/conclair |
| `PORT` | 8115 | uvicorn bind port |
| `LOG_LEVEL` | INFO | logging level |
| `DB_POOL_SIZE` | 5 | SQLAlchemy async pool |
| `DB_MAX_OVERFLOW` | 10 | pool overflow |
| `SANCTION_RECORDING_SINCE` | (未設定) | close sanction の記録が始まった instant。**未設定だと `closes_thread_by_non_owner` が 1 件も出ない**。deploy 時に設定する。naive 値は UTC 扱い |

## 拡張ポイント

`docs/api-design.md` §6 に v1 スコープ外 (認証 / cross-project references / thread rename/merge/supersede / 添付 / WebSocket / 全文検索) が列挙されている。必要時にここに endpoint を追加する流儀。

UI (`/ui`) も **loopback bind + auth なし** が前提。VPN 越しで複数人に開放するなら、まず `web/routes.py` 全体に session-based auth 層を被せ、`HX-Trigger`/`HX-Redirect` 等のヘッダ運用を変えずに保つのが筋。CSRF 対策は現状 same-origin + form のみで成立しているが、cross-origin にする場合は再設計が必要。

## 関連プロジェクト

- [spirrow-magickit](https://github.com/SpirrowGames/spirrow-magickit) — MCP wrapper、AI session が叩く入口
- [spirrow-voxelworld](https://github.com/SpirrowGames/spirrow-voxelworld) — chatroom 機構の utility 利用者・spec オーナー
- 共有 infra: `{{PATH_SERVICES_ROOT}}/infra/` (postgres + redis docker-compose)
