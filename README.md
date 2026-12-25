# Tela Generation Console

[日本語](#日本語) / [English](#english)

![icon](tela_generation_console_icon.png)

UI labels are short, one-line text.

## 日本語

tela（MiniMax H3）用のローカル動画生成コンソールです。ComfyUIのノードを
繋いだり、エージェントに最適化させたりするのが面倒な人向けに、
「IN／OUTフレーム＋参照画像＋プロンプト」を入れるだけで生成できる
ブラウザUIを用意しました。

![Tela Generation Console メイン画面](docs/screenshot_main.jpg)

> **非公式プロジェクトです。** 本リポジトリは
> [sfumato-ai/tela](https://github.com/sfumato-ai/tela) の公式UIではなく、
> Sfumato AI とは無関係の独立したインターフェース層です。
> tela本体・CUDAランタイム・モデル重みは同梱していません。

### telaとは／このコンソールとは

[tela](https://github.com/sfumato-ai/tela) は、MiniMax-H3 系モデル
（Ref2VA／FL2VA など）をローカルGPUで動かす、C++20＋CUDAの
単一バイナリ推論エンジンです。Pythonのノードグラフを手で繋ぐ代わりに、
CLIフラグやHTTPサーバーから決定的に呼べるのが公式の売りで、
対応GPUは RTX 30／40／50 系（`sm_86`／`sm_89`／`sm_120` の
配布バイナリ。RTX 20系はソースビルド、A100等の `sm_80` は非対応）、
ベータ版のため v1.0.0 までは仕様が変わる可能性があります。

ただしCLIは、フラグ・モデルファイル名・参照の書き方を覚える必要があり、
「ノード配線は面倒だけど、コマンドも面倒」という人には入口がありません。
このコンソールはその間を埋めるもので、やることは単純です。

1. **01 Input**：モードを選び、IN／OUTフレームと参照画像を入れる
2. **02 Prompt**：簡単な日本語の指示を書く（任意でOllamaが英語プロンプトへ変換）、
   または英語プロンプトを直接書く。サイズ・秒数・シードを決める
3. **03 Output & Queue**：「Generate」でキューへ投入し、完成カードで
   プレビュー・ダウンロード、必要ならその場でアップスケール
4. **04 System**：GPU／VRAM（GPU全体）／CPU／RAMのグラフで、生成中かどうかと
   取り合いが起きていないかを確認する

生成そのものは tela 本体（`tela render`）が実行します。このUIは
入力を集めてコマンドを組み立て、キューと進捗と出力を管理するだけなので、
画質・速度・対応モデルは tela 本体とモデル重みに依存します。

### 他のTela UIとの違い（正直な位置づけ）

コミュニティには先行する高機能なUIがあります。例えば
[panxxpan/Tela-H3-Studio](https://github.com/panxxpan/Tela-H3-Studio) は
Beginner／Pro の2ワークスペース、モデル自動ダウンロード、マルチGPU選択、
キャラ差し替え、16MP静止画、ストーリーボード等まで備えた
本格ワークベンチです。MarsSovereign の Tela WebUI も
H3-Image／Ideogram／長尺連結など広い範囲をカバーしています。

このコンソールは、それらと機能の広さで競うものではありません。
意図的に範囲を絞っています。

| | このコンソール | 高機能ワークベンチ系UI |
|---|---|---|
| 主目的 | 動画を「入れて押す」で作る | telaの全機能を使い切る |
| 対象モデル | MiniMax H3 動画（FL2VA／Ref2VA）中心 | H3-Image、Ideogram、差し替え等も |
| モデル入手 | 不足分をUIから自動ダウンロード（検証付き） | 自動ダウンロード／モデル管理あり |
| 依存 | Python標準ライブラリのみ、pip不要 | プロジェクトにより追加依存あり |
| 日本語 | 日本語の指示→英語プロンプト変換が主役、UI12言語 | 英語／中国語中心のものが多い |
| 見た目 | テーマ5種＋キャラクター表示 | ワークベンチ型が中心 |

「まず1本作りたい」「日本語で指示したい」「ComfyUIのモデルフォルダを
そのまま使いたい」人向けです。モデル管理・静止画・細かいサンプラー制御が
必要になったら、上記の先行UIや tela 公式CLI／ComfyUIノードへ
移るのが正直な使い分けです。

### 3つのモードの使い分け

- **通常（IN／OUTフレーム＋参照画像）**
  INフレームを入れると「その絵が動き出す」生成になります。
  OUTフレームも入れると、IN→OUTの変化へ向かう動きになります
  （FL2VA）。参照画像は見た目の補助で、1枚目が主役キャラ
  （顔・髪の長さ・体型を維持）、2枚目以降は衣装・小物・背景の役割です。
  フレームなし・プロンプトだけでも生成できます。
- **人物強化（identity lock）**
  参照画像1枚目の顔・髪・体型を強く固定します。同じキャラを
  場面違いで何本も作るとき用です。プロンプト変換時も
  「同じ顔・同じ髪の長さ・同じ体型」を明示する文が自動で補われます。
  ただし完全な同一人物保証ではなく、大きく速い動きでは
  手・髪が崩れることがあります。小さくゆっくりした動きの方が安定します。
- **V2V動きトレース**
  1番目に動き元の動画、2番目以降に置換したいキャラ画像を入れます。
  元動画の動きとカメラを、別キャラへトレースします。
  2人同時置換も実証済みで、その場合は左右の位置と服・髪を
  プロンプトに具体的に書くのがコツです。参照動画は1本までです。

### マルチLoRA詳細設定（v62）

設定（歯車）の「詳細設定（マルチLoRA）」をONにすると、生成画面に
LoRAパネルが出ます。`models/loras` 内の `.safetensors` を最大8本まで
同時に適用でき、強度は -2.0〜2.0（マイナス指定可）、組み合わせは
プリセットとして保存・呼び出しできます。現在のモード（FL2VA／Ref2VA）と
合わないと判定できるLoRAは理由付きでグレーアウトされ、判定できないものは
「不明」表示で選択可能です。OFFの時は通常生成と同一挙動です。

### サイズ・秒数・シード

- サイズは `1024x576`（16:9、既定）／`1280x704`／`768x768`／
  `576x1024`（縦）から選べます。大きくするほどGPU時間とVRAMが増えます。
- 秒数は1〜30秒（24fps換算、例：5.2秒＝125フレーム）。
  長いほど生成時間だけでなく、後半の破綻・別人化のリスクも増えます。
  まず5秒前後で当たりを取り、良ければ伸ばすのがおすすめです。
- シードを固定すると、プロンプトを少し変えた比較がしやすくなります。
  変えると同じ指示でも別の当たりが出ます。

### 音声・効果音チェック

プロンプト欄の下に「🎙 音声を入れる」「🔊 効果音を入れる」の
チェックがあります（既定は両方オン、選択はブラウザに保存）。

- 両方オン：セリフ／声＋効果音・環境音を生成します
- 音声のみ：声だけ。効果音・環境音・音楽は入れません
- 効果音のみ：セリフ・声なし。効果音・環境音だけ生成します
- 両方オフ：無音（`--audio none` で音声トラック自体を作りません）

V2Vで「元動画の音声をそのまま使う」がオンでも、片方をオフにすると
元音声はそのまま使わず、選んだ音だけを生成します（声と効果音は
元トラックから分離できないため）。両方オン＋元音声オンの時だけ
元音声をそのまま使います。VRAM予算は8GB固定で生成します。

チェック状態は日本語指示→プロンプト変換
にも反映されます。

### セリフ欄（日本語セリフ指定）

日本語指示の下のセリフ欄に、話者／声の説明／開始秒／日本語セリフを
複数行追加できます。セリフ本文は変換で書き換えられず、そのまま
公式形式で生成プロンプトへ確定挿入され、音声チェックは自動で
オンになります。絵コンテの各カットにもセリフ欄があります
（空欄カットは喋りません）。短いセリフが安定します。発話時刻は
近似的で、秒単位の厳密指定は保証されません。

### シネマモード：カメラ・効果指定チェック（v37）

プロンプト欄の下の「🎬 シネマモード」をONにすると、昔のブラウン管（CRT）の電源ONのように中央の点から横一本線が膨らんで「🎥 カメラ指定」が現れます（蛍光体グロー・フリッカー・走査線・湾曲ビネット付き。OFFでは横線へ潰れて点で消えます。動きを減らす設定の環境では即時開閉）（普段はOFFで非表示、状態はブラウザに保存）。OFFの間は選択が残っていてもプロンプトへ組み込みません。ショットサイズ、
カメラアングル、カメラワーク、レンズ・被写界深度（魚眼・超広角・チルトシフト含む）、構図、照明・質感、
質感（フィルムグレイン／アナモルフィックレンズフレア／モノクロ等）、
時間・空気（スローモーション／雨／ネオン照明等）、
特殊効果（マッチカット／タイムラプス／赤外線風等）の
9カテゴリ・全98択を、各項目横の大きなマネキン画像／アニメーションGIF（112px）を見ながらチェックで選ぶだけで、選択内容が具体的な撮影指示として生成プロンプトへ自動で組み込まれます。ショットサイズは複数選択でき、選択順に被写体サイズが遷移します（例：全身遠景→商品アップ→指先ドアップ→目ドアップ）。照明も複数選択でき、逆光＋リムライトのような同時指定に対応します。

- ショットサイズ・カメラワーク・照明・効果系は複数可（ショットサイズは選択順に遷移）。その他のカメラ系は各カテゴリ1つまで。もう一度押すと解除、
  「クリア」で全解除。選択はブラウザに保存されます
- 選んだ効果だけに開始秒／終了秒と強さ（弱め／普通／強め）の入力欄が
  現れます。空欄は全編（`throughout`）です。例：
  `EFFECTS: 0-2s: slow motion; 3-5s: anamorphic lens flare (strong); throughout: film grain`
- 人間が入れた秒数指定（本文中の区間・効果の開始/終了秒）は変換で
  変更禁止として正確に保持します。秒数指定なしの効果は、本文に場面
  区間があればOllamaが合う区間へ割り振ることがあり、区間がなければ
  全編（`throughout`）です。割り振り結果は最終プロンプトの
  `EFFECTS:` 行で確認できます
- 日本語指示→Ollama変換の成否に依存せず、変換後にサーバー側で
  `CAMERA:` / `EFFECTS:` 行を決定的に確定反映します（既存行は置換）。
  英語プロンプト直書きでも追記され、重複追記はしません
- 未選択なら従来どおりのプロンプトで生成します

### 絵コンテモード＋プロジェクト保存レポート（v38）

「🎞 絵コンテモード」をONにすると、カット行が現れます。各カットの**左に画像をドラッグ＆ドロップ**（クリック選択も可、画像は任意）、**右に簡単な説明**、**セリフ（任意・空欄OK。書くと日本語セリフとしてプロンプトへ組み込まれ、そのカットで喋る指定になります。空欄カットは喋りません）**と秒数（空欄=自動配分）を入れ、「✨ プロンプトへ変換」でカット列＋シネマ指定から生成プロンプトを作ります（Ollamaで整える／説明文から直接変換の切替可）。プロンプトを確認・手直ししてから、通常の「▶ 生成する」で生成します。1カット目の画像はINフレーム候補、全カット画像は参照画像として渡されます（最大8枚、カットは最大12）。

「💾 プロジェクト保存レポート」は、同じ動画をまた作れるよう、プロンプト／シネマ指定／IN・OUTフレーム／参照画像／絵コンテ／シード／秒数／変換モデル／設定／生成結果を `projects/<id>/` に保存します（サーバー再起動でも消えません）。読み込むと全設定と画像が復元され、同じシードで再生成できます。`report.md` には再現手順、設定、絵コンテ表、画像素材のSHA256、生成結果と最終プロンプトが記録され、UIからダウンロードできます。

### 延長（続きを生成）＋区間結合（v60）

完成動画をOUTPUT MONITORで選ぶと、その下の「🔗 延長」パネルで
**「▶ 続きを生成」**が押せます。元動画の最後の安定フレーム（終端0.6秒から
ブレの少ないフレームを自動選択）が次のINフレームになり、プロンプト
（編集可能）／参照画像／シネマ指定／秒数／音声・効果音設定を引き継ぎます。
**人物強化モードで作った動画なら、人物強化と人物参照画像を自動で
引き継ぎ**、「人物強化を引き継ぎました」と表示されます。内部指示は
「最後のフレーム＝ポーズ・背景・カメラ位置、参照画像＝顔・髪・衣装」と
役割分担します。延長は出力・キュー側の延長パネルから行います。続きでも同じ人物・同じ参照画像を使います。

- **繰り返し回数**を指定すると、その回数だけ自動で区間を生成し、
  「最後に1本へ結合」がONなら自動で1本のmp4へ結合して書き出します
  （合計10区間まで）。結合時は次区間の冒頭重複4フレームを切り、
  4フレームのクロスフェードで継ぎ目を緩和します
- 区間はタイムライン **[1][2][3]…** で保持され、区間ごとに
  **「ここだけ作り直す」**（リテイク）と「外す」ができます。途中区間を
  作り直すと後続区間は継ぎ目が古くなるため破線表示になります
- **継ぎ目QCスコア**が区間ごとに表示されます（前区間末尾と次区間冒頭の
  フレーム差分・色味差・エッジ比、区間内の通常の動き量で補正）。
  70点未満の区間だけ「作り直し推奨」が出ます
- 「🎞 絵コンテのカットを区間プロンプトにする（セリフも区間へ入る）」を
  ONにすると、絵コンテの各カット説明がそのまま延長区間のプロンプト列に
  なります。各カットのセリフ（話者・声の説明・開始秒）も対応する区間へ
  公式形式 `The ... (S1) says: <d>[Japanese] セリフ</d>` で確定挿入され、
  本文はOllama変換で改変されません。セリフ空欄のカットは喋らず、
  セリフがある場合は音声が自動でONになります。区間セリフはプロジェクト
  保存レポートの延長表にも記録されます
  （絵コンテ＋延長＋区間リテイク＋自動結合の一連の流れ）
- プロジェクト保存レポートにも区間構成・各区間プロンプト・引き継ぎ設定・
  継ぎ目QCが記録されます

繋ぐほど顔・衣装・背景のドリフトは少しずつ積み重なります。人物参照を
毎区間引き継ぐことで抑えますが、無限に同一人物を保てる保証はありません。
継ぎ目QCと区間リテイクで悪い区間だけ直す運用を想定しています。

### 自動QC＋QCフィードバック再生成（v39/v46）

完成動画はOUTPUT MONITOR下で自動QCされ、スコアと怪しい区間（黒フレーム／静止／急変／顔・手急変／文字崩れ・溶け／ぼけ等）の候補が表示されます。指摘がある場合は「修正方向」と「🛠 QC指摘で再生成」ボタンが出ます。押すと、指摘ごとの修正指示（動きを小さくゆっくりに／シャープに／文字・ロゴなし強化／明るく／止まらず動く／急変なしで滑らかに／音声を入れる）を英語の確定ブロックとして元プロンプトへ足し、元ジョブ設定を引き継いで再生成をキュー投入します。シードは新しい／同じを選択でき、プロジェクトのreport.mdにも元ジョブ・QCスコア・修正方向が記録されます。QCは候補検出であり、崩れの断定ではありません。動画の下の「◀ 前／次 ▶」ボタンで完成動画を前後に切り替えられ、QC結果も連動して保持されます。手動で切り替えた後は、キューの次の動画が完成しても表示とQCは奪われず、「🆕 最新 ▶」で最新へ戻れます。

### 日本語指示→英語プロンプト変換（Ollama、任意）

「メイド喫茶で笑顔で手を振って、最後にウインク。カメラはゆっくり寄る」
のような簡単な指示を、PC内のOllama（ローカルLLM）で
MiniMax H3 向けの詳細な英語プロンプトへ変換します。
変換結果は編集可能な欄に入るので、直してから生成できます。
外部送信はしません。生成開始時にはLLMをVRAMから解放し、
GPUを生成側へ明け渡します。Ollamaが無くても、英語プロンプトを
直接書けば生成できます。変換精度は使うLLMに依存します。

プロンプトのコツ：

- 動きは「誰が・何を・どの順番で」を時系列で書く。1カット1動作が安定します
- カメラは固定／ゆっくり寄る／少し横へ、程度に抑えると輪郭が溶けにくいです。
  高速移動＋カメラの大回転を重ねると顔・手・髪が崩れやすくなります
- 参照画像を使う場合は、どの画像が誰か（1枚目＝主役）を意識して書きます
- 文字・ロゴ・数字を画面に入れる指示は崩れやすいので、後工程で重ねる方が確実です

### キューと生成中の挙動

- 待ちキューは最大20件、FIFO（入れた順）です。ブラウザを更新しても生成は止まりません
  （生成はサーバー側で管理しています）。過去ジョブは新しい5件だけ表示し、
  それより古い分は折り畳まれます（ボタンで展開できます）。サーバーを再起動すると
  投入ジョブ（履歴・キュー）はクリアされます。保存先フォルダへコピー済みの
  完成ファイルは残ります。完成した動画／画像はOUTPUT MONITORに自動表示され
  （最新完成を自動で切り替え）、完了ジョブカードを押すとモニター表示を切り替えられます。
- ComfyUIや別のtelaが生成中の間は、順番が来ても待機してから開始し、
  GPUの取り合いによる極端な遅延を避けます。左下のシステムグラフで
  GPU使用率・VRAM（GPU全体）・温度と、直近約2分の推移を確認できます。
- 目安（RTX 4070 Ti実測）：1024×576・約5.2秒で約130秒。
  他のGPU作業（学習・別生成）と同時実行すると数倍〜10倍遅くなることが
  あるため、遅いと感じたらまずグラフと他プロセスを確認してください。

### アップスケール（Real-CUGAN）

完成ジョブカードの「⬆ アップスケール」から、または出力パネルの
アップスケール欄から、動画／画像を Real-CUGAN（MIT、アニメ向け）で
2x・3x・4x・FHD上限（長辺1920）に拡大できます。
動画はフレーム分解→一括拡大→再エンコードまで自動です。

![アップスケール Before / After](docs/upscale_before_after.jpg)

実測（2026-12-20、RTX 4070 Ti、生成と並行）：
画像1024×576→2048×1152が約5秒、動画12フレームの一括拡大＋
NVENC再エンコードまで成功。アップスケールは解像度を上げるもので、
生成時点で崩れた手・顔を直すものではありません。先に生成側で
当たりを引いてから拡大するのが順序です。

### テーマと言語

- テーマ5種：みお（キャラクター表示、まばたき・にっこり・口パクが
  ランダム間隔で動きます）／サイバー（キャラなし）／明るいシンプル／
  パステル／黒系。右下の歯車ボタンから切り替え、ブラウザに保存されます。
  みお以外のテーマではUI文も通常の文章になります。
- 言語12種：日本語・English・简体中文・繁體中文・한국어・Español・
  Français・Deutsch・Português・Русский・العربية（RTL）・हिन्दी。
  歯車設定から切り替え、ブラウザ言語の自動判定と `?lang=es` のような
  URL指定にも対応します。言語を変えても生成条件は変わりません。

### よくある詰まり

- **生成が異常に遅い**：他のGPU作業（LoRA学習、ComfyUI、LM Studioの
  モデル常駐など）と取り合っている可能性が高いです。システムグラフの
  VRAMが満杯に近い場合は、他方を止めるか終わるのを待ってください。
- **生成開始直後にVRAM不足（OOM）で落ちる**：ComfyUIのキューが空でも
  モデルがVRAMに常駐していると起きます。v23以降は生成直前に、キュー空の
  ComfyUI（既定8188/8189）へ自動でモデル解放を送ってから生成します
  （生成中のComfyUIには触りません）。エラー文面にはtelaログ末尾も出ます。
- **モデルが見つからない**：システム欄のモデル一覧を確認し、不足分は
  その場で自動ダウンロードできます。ComfyUIのモデルフォルダを
  `TELA_MODELS` でそのまま指しても構いません。
- **Ollama変換ができない**：Ollama未導入でも生成自体は可能です。
  英語プロンプトを直接書いてください。変換を使う場合はOllamaを起動し、
  変換用LLMを取得しておいてください。
- **顔が変わる／手が崩れる**：人物強化モード＋参照1枚目を主役にし、
  動きを小さくゆっくりに、カメラを抑えてください。それでも崩れる
  カットは、シードを変えて引き直す方が早いことが多いです。
- **30秒が破綻する**：仕様上は指定できますが、長尺ほど後半が不安定です。
  短いカットを分けて作り、編集で繋ぐ方が安定します。

### 対応していないこと

- 静止画生成（H3-Image／Ideogram）、サンプラー等の細部制御は
  このUIの範囲外です。必要な場合は tela 公式CLIや先行UIを使ってください。
- Windows前提です（起動バッチ、保存先ピッカー等）。サーバー自体は
  Python標準ライブラリのみですが、他OSでの動作は未検証です。

### できること

- INフレーム／OUTフレーム（任意）＋参照画像 最大8枚＋参照動画1本（V2V動きトレース）
- 1〜30秒指定（24fps換算。長いほどGPU時間と破綻リスクが増えます）
- 人物固定モード（参照1枚目で顔・髪・体型を固定）
- 生成キュー（待ち最大20件、FIFO。過去ジョブは新しい5件表示＋古い分は折り畳み、サーバー再起動で履歴・キューをクリア）
- 日本語の簡単な指示 → OllamaのローカルLLMで英語プロンプトへ変換（任意）
- アップスケール：Real-CUGAN（MIT、アニメ向け）で動画／画像を2x・3x・4x・
  FHD上限（長辺1920）。完了ジョブカードの「⬆ アップスケール」からも実行可
- GPU／CPU／RAM／VRAM（GPU全体）のリアルタイムグラフ＋生成中表示
- マルチGPU選択：システム欄で生成に使うGPUを選べます（グラフも選択GPU表示。
  選択はブラウザとプロジェクトに保存）
- モデル自動ダウンロード：必要モデル7点（合計約66GB）の有無をシステム欄に
  表示し、不足分だけ公式配布元（Comfy-Org/MiniMax-H3、
  lightx2v/Minimax-h3-Turbo）からレジューム対応で取得、
  サイズ＋SHA256検証後に配置します（実行キー必須、キャンセル可）
- 保存先フォルダ指定（エクスプローラー風ピッカー付き）
- テーマ5種（みお／サイバー／明るいシンプル／パステル／黒系）、
  歯車ボタンから設定。みおテーマではまばたき・にっこり・口パクが動きます
- 12言語ローカライズ（日本語・English・简体中文・繁體中文・한국어・
  Español・Français・Deutsch・Português・Русский・العربية・हिन्दी）

### 必要なもの（各自ダウンロード）

このUI単体では生成できません。以下を各自取得してください。
モデル重み・LLMは同梱していません。

| 必要なもの | 必須/任意 | 入手先 |
|---|---|---|
| Windows PC + NVIDIA GPU（VRAM 8GB以上目安） | 必須 | — |
| Python 3.10以降（標準ライブラリのみ、pip不要） | 必須 | https://www.python.org/ |
| tela 本体（tela.exe） | 必須 | https://github.com/sfumato-ai/tela |
| MiniMax H3 モデル重み（下記ファイル名） | 必須 | UIから自動ダウンロード可 |
| turbo LoRA（下記ファイル名） | 必須 | UIから自動ダウンロード可 |
| ffmpeg / ffprobe | 必須 | https://ffmpeg.org/ （PATHに通す） |
| Real-CUGAN ncnn-vulkan | アップスケール時のみ | https://github.com/nihui/realcugan-ncnn-vulkan/releases |
| Ollama + 日本語変換用LLM | 任意 | https://ollama.com/ |

モデルフォルダ（`TELA_MODELS`）に置くファイル（コードが固定参照します。
不足分はUIのシステム欄から自動ダウンロードできます）:

- `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors`（21.0GB）
- `diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors`（21.0GB）
- `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（15.7GB）
- `vae/minimax_h3_video_vae_fp16.safetensors`（5.2GB）
- `vae/minimax_h3_audio_vae_fp32.safetensors`（0.6GB）
- `loras/minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors`（2.0GB）
- `loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`（2.0GB）

ComfyUIがインストールされていなくても、モデルファイルさえあれば使えます
（既存ComfyUIのモデルフォルダを `TELA_MODELS` で指してもOK）。
Ollamaは無くても英語プロンプト直書きで生成できます。入れると
日本語の簡単な指示から詳細な英語プロンプトへ変換でき、精度が上がります。

### インストール

1. tela 本体を導入する。公式案内は PowerShell で
   `irm https://raw.githubusercontent.com/sfumato-ai/tela/main/install.ps1 | iex`
   とする形式ですが、ネット上のスクリプトをそのまま実行する形のため、
   Microsoft Defender に `Trojan:Win32/Commando.C!ml` と判定される
   場合があります。本READMEでは、スクリプトを一度保存して中身を
   確認してから実行する手順を推奨します。

   ```powershell
   # 1) インストーラをファイルとして保存する（この時点では実行しない）
   Invoke-WebRequest -Uri https://raw.githubusercontent.com/sfumato-ai/tela/main/install.ps1 -OutFile .\install.ps1

   # 2) 中身を確認する（取得元URL・配置先・実行内容が公式どおりか）
   notepad .\install.ps1
   Get-FileHash .\install.ps1 -Algorithm SHA256

   # 3) 確認できたら実行する
   Unblock-File .\install.ps1
   .\install.ps1
   ```

   実行ポリシーで止まる場合は、中身を確認済みであることを前提に
   `powershell -ExecutionPolicy Bypass -File .\install.ps1` としてください。
   いずれの場合も、取得元が公式リポジトリ
   [sfumato-ai/tela](https://github.com/sfumato-ai/tela) であることを
   確認してから実行してください。
2. モデル重みとLoRAをモデルフォルダに置く（不足分は起動後UIから自動ダウンロード可）
3. このリポジトリをダウンロードし、`config.example.bat` を参考に
   環境変数で各パスを指定する（未指定時の既定は下表）
4. `launch_tela_generation_console.bat` をダブルクリックする
   （サーバー未起動なら起動し、ブラウザで http://127.0.0.1:8766/ を開きます）
5. 初回起動時に自動生成される実行キー（`key.txt`）をUIに入力する

| 環境変数 | 既定値 | 用途 |
|---|---|---|
| `TELA_EXE` | `..\bin\tela.exe`（このフォルダの親の bin） | tela本体 |
| `TELA_MODELS` | `.\models` | モデルフォルダ |
| `TELA_FFMPEG` / `TELA_FFPROBE` | PATH探索 | ffmpeg |
| `TELA_REALCUGAN` | `.\tools\realcugan\realcugan-ncnn-vulkan-20220728-windows\realcugan-ncnn-vulkan.exe` | アップスケール |
| `TELA_UI_BIND` | `127.0.0.1` | 待ち受けアドレス |
| `TELA_UI_PORT` | `8766` | ポート |
| `TELA_COMFY_PORTS` | `8188,8189` | 生成中判定するComfyUIポート（空文字で無効化） |
| `OLLAMA_URL` / `OLLAMA_EXE` / `OLLAMA_MODEL` | `http://127.0.0.1:11434` / PATH探索 / `jaahas/qwen3.5-uncensored:9b` | 日本語変換 |

### セキュリティ（ダウンロードと実行について）

- **コンソール側は実行ファイルをダウンロードしません。**
  exe／dll／ps1／py 等のコードをネットから取得して実行する経路は
  ありません。ランチャー（`launch_tela_generation_console.bat`）が
  実行するのは同梱の `launch_tela.ps1` のみで、ネットからコードを
  取得しません。
- **ネットから取得するのはモデル重みのみです。** 必要モデル7点
  （`.safetensors`、合計約66GB）を、コードに固定された公式配布元
  （Comfy-Org/MiniMax-H3、lightx2v/Minimax-h3-Turbo）から取得します。
  `.safetensors` はデータ形式で、任意コード実行を含みません。
- **取得はボタン押下時のみです。** UIシステム欄のダウンロード
  ボタンを押した時だけ開始し（実行キー必須）、自動では開始しません。
  取得中は `.part` ファイルに保存し、サイズ＋SHA256検証に合格した
  ものだけを正式なファイル名で配置します。検証に失敗したファイルは
  削除されます。
- モデル重みを手動でモデルフォルダに配置すれば、ダウンロード機能を
  使わずに利用できます。
- tela本体のインストーラについては、上記インストール手順のとおり
  スクリプトを保存して中身を確認してから実行してください。
  `irm ... | iex` 形式は、公式インストーラであっても
  アンチウイルスに判定されやすい形です。

### 注意事項

- 既定バインドは `127.0.0.1`（このPCのみ）。LANやTailscale越しに開く場合は
  `TELA_UI_BIND` を変更してください。その場合、保存先指定とフォルダ選択は
  ファイル書き込み／一覧取得の経路になるため、実行キーを他人に渡さないでください。
- 実行キー（`key.txt`）は初回起動時に自動生成されます。共有・コミットしないでください。
- 生成中はGPU／VRAMを大きく使います。ComfyUIや別のtelaが生成中の間は、
  キューの順番が来ても待機してから開始します。ブラウザを更新しても生成は止まりません。
- 目安: 1024×576・約5.2秒 ≈ 130秒（RTX 4070 Ti実測）。30秒指定は
  その分GPU時間と破綻リスクが増えます。
- システムグラフはローカル実測のみで外部送信しません。`nvidia-smi` が
  無い環境ではGPU欄が「—」になります。
- アップスケール実測（2026-12-20、RTX 4070 Ti、生成と並行）:
  画像1024×576→2048×1152 約5秒、動画12フレーム一括＋NVENC再エンコードまで成功。

### ライセンス

- このUIのコード: MIT（[LICENSE](LICENSE)）
- みおのキャラクター画像（アイコン・背景・表情差分）: MITの対象外です。
  権利は作者に帰属します。再配布・商用利用は作者の許可が必要です（[ASSETS.md](ASSETS.md)）。
  キャラなしで使いたい場合はテーマをサイバー／明るいシンプル／パステル／黒系に切り替えてください。
- tela本体: BUSL-1.1（ライセンサー: ScrapeGraphAI Inc. d/b/a Sfumato AI）。
  非本番利用は可能で、商用ライセンスなしの本番利用は、個人の私的・非商用利用、
  認定学術・非営利研究機関の非商用研究・教育、または総財務（直近12ヶ月の総売上・
  累計外部調達額・年間運営予算の最大値、関連会社合算）100万米ドル未満の個人・法人に
  認められます。総財務100万米ドル以上の第三者向けホワイトラベル／マネージド
  ホスティングや、公式と直接競合する単体の汎用ホスト型推論API提供は対象外で、
  商用ライセンスが必要です（利用中に100万米ドルに達した場合は60日間の猶予あり）。
  このリリースのChange Dateは2030-12-07で、以降そのバージョンはApache-2.0に
  なります。「Tela」の名称・ロゴ等の商標権は付与されず、公式（Sfumato AI）の
  ものです。本プロジェクトは互換性説明のためにのみ名称を使い、提携・承認関係は
  ありません。tela本体は同梱・再配布していないため、公式配布元から
  [公式LICENSE](https://github.com/sfumato-ai/tela/blob/main/LICENSE)と一緒に
  取得してください。商用ライセンスの案内は
  [ENTERPRISE.md](https://github.com/sfumato-ai/tela/blob/main/ENTERPRISE.md)
  （enterprise@scrapegraphai.com）です。
- Real-CUGAN: MIT（Copyright (c) 2019 nihui）。同梱せず公式リリースへ誘導しています。
- Orbitronフォント（生成％表示用、数字と％のみのサブセットを埋め込み）:
  SIL Open Font License 1.1（[ORBITRON_OFL.txt](ORBITRON_OFL.txt)）。商用利用・同梱可。
- ffmpeg／Ollama: 同梱していません。利用者が導入したものを呼び出すだけです。
  ffmpegはLGPL-2.1以降（GPLコンポーネント入りビルドあり）、Ollamaと各LLMは
  それぞれのライセンスに従ってください。
- モデル重み・LoRA・LLMは同梱しておらず、telaのライセンス対象でもありません。
  それぞれの上流ライセンスに従ってください。特に商用・収益化利用の前に確認を。
- 第三者ライセンスのまとめは [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
  上記は要約で法的助言ではなく、各公式ライセンス文が優先します。

---

## English

A local video-generation console for tela (MiniMax H3). For people who find
wiring ComfyUI nodes — or having an agent optimize them — too much hassle:
just drop in IN/OUT frames, reference images and a prompt, and generate.

![Tela Generation Console main screen](docs/screenshot_main.jpg)

> **Unofficial project.** This is not an official UI for
> [sfumato-ai/tela](https://github.com/sfumato-ai/tela) and is not affiliated
> with Sfumato AI. The tela engine, CUDA runtime and model weights are
> **not** bundled.

### What tela is, and what this console is

[tela](https://github.com/sfumato-ai/tela) is a single-binary C++20/CUDA
inference engine that runs MiniMax-H3 family models (Ref2VA / FL2VA and
more) on a local GPU — deterministic CLI flags and an HTTP server instead of
hand-wired Python node graphs. Release binaries target RTX 30/40/50 series
(`sm_86` / `sm_89` / `sm_120`; RTX 20 needs a source build, `sm_80` such as
A100 is unsupported), and it is beta software until v1.0.0, so flags may change.

The CLI still asks you to remember flags, weight filenames and reference
syntax. This console fills that gap with four panels:

1. **01 Input** — pick a mode, add IN/OUT frames and reference images
2. **02 Prompt** — write a simple idea (optionally converted to a detailed
   English prompt by a local Ollama LLM) or write the English prompt
   directly; set size, duration and seed
3. **03 Output & Queue** — press Generate, then preview / download from the
   finished job card, and upscale in place if needed
4. **04 System** — GPU / VRAM (whole GPU) / CPU / RAM graphs so you can see whether
   generation is running and whether something else is hogging the GPU

Generation itself is done by tela (`tela render`). This UI only collects
inputs, builds the command, and manages the queue, progress and outputs —
quality, speed and model support depend on tela and the weights.

### How this differs from other Tela UIs (honest positioning)

The community already has full-featured UIs. For example,
[panxxpan/Tela-H3-Studio](https://github.com/panxxpan/Tela-H3-Studio) is a
proper workbench with Beginner/Pro workspaces, automatic model downloads,
multi-GPU selection, character swap, 16 MP stills and storyboards, and
MarsSovereign's Tela WebUI covers H3-Image, Ideogram and long-video chaining.

This console does not compete on breadth. It is deliberately narrow:

| | This console | Full workbench UIs |
|---|---|---|
| Goal | Make a video by "drop in and press" | Use every tela feature |
| Models | MiniMax H3 video (FL2VA / Ref2VA) | Also H3-Image, Ideogram, swap, … |
| Weights | You place them (exact filenames listed) | Auto-download / model manager |
| Dependencies | Python standard library only, no pip | Varies by project |
| Language | Japanese idea → English prompt is the headline; 12 UI languages | Mostly English / Chinese |
| Look | 5 themes + animated character | Workbench-style |

It is for people who want a first clip quickly, want to direct in Japanese,
or want to reuse an existing ComfyUI models folder. When you need model
management, stills, or fine sampler control, move to the UIs above, the
official tela CLI, or ComfyUI nodes.

### The three modes

- **Normal (IN/OUT frame + references)** — an IN frame makes "this
  image starts moving"; adding an OUT frame steers the motion toward that
  ending (FL2VA). Reference #1 is the main character (face, hair length and
  body kept); #2 onward are outfit / props / background. Prompt-only works too.
- **Identity lock** — strongly fixes face, hair and body from reference #1,
  for making many clips of the same character. Prompt conversion also adds
  explicit same-face / same-hair-length / same-body wording. It is not a
  guarantee: large fast motion can still break hands and hair, so small,
  slow movements are more stable.
- **V2V motion trace** — first item is the source video, the rest are
  replacement character images; the source motion and camera are traced
  onto them. Two-person replacement is verified; describe left/right
  positions plus outfit and hair concretely. One reference video maximum.

### Size, duration, seed

- Sizes: `1024x576` (16:9, default), `1280x704`, `768x768`, `576x1024`
  (portrait). Larger costs more GPU time and VRAM.
- Duration 1–30 s at 24 fps (e.g. 5.2 s = 125 frames). Longer means more
  time and more breakup / identity-drift risk near the end. Find a good
  ~5 s take first, then extend.
- A fixed seed makes prompt tweaks comparable; changing it draws a new take.

### Voice / sound-effects checkboxes

Under the prompt box there are “🎙 Include voice” and
“🔊 Include sound effects” checkboxes (both on by default;
your choice is saved in the browser).

- Both on: dialogue/voice plus sound effects and ambient sound
- Voice only: voice only — no effects, ambient noise or music
- Sound effects only: no speech or vocal sounds, effects/ambient only
- Both off: silent (`--audio none`, no audio track at all)

In V2V, even with “Keep the source video audio” on, turning one
checkbox off stops reusing the source track and generates only the
selected sound (voice and effects cannot be separated from the
source track). The source audio is reused verbatim only when both
checkboxes and keep-source-audio are on. The checkbox state also
feeds the Japanese-idea → prompt conversion.

### Dialogue lines (exact Japanese speech)

Under the Japanese idea box, add dialogue rows (speaker / voice
description / start second / Japanese line). The line text is never
rewritten by conversion; it is inserted verbatim in the official
format into the generation prompt, and the voice checkbox turns on
automatically. Each storyboard cut also has a dialogue field (empty
cuts stay silent). Short lines are most stable; speech timing is
approximate, not second-exact.

### Cinema mode: camera & effect picker (v37)

Turn on “🎬 Cinema mode” under the prompt box and the “🎥 Camera” section powers on like an old CRT: a centre dot blooms into a horizontal phosphor line, expands vertically with flicker, scanlines and a curved vignette, then settles (turning off collapses it back to a line and a dot; reduced-motion environments get instant open/close) (off and hidden by default; the state is saved in the browser). While off, kept choices are not added to the prompt: 98 checkbox
choices, each with a large 112px mannequin thumbnail or animated GIF,
across nine categories — shot size, camera angle, camera movement,
lens / depth of field (incl. fisheye, ultra-wide, tilt-shift),
composition, lighting / look, texture (film grain, anamorphic lens
flare, black and white, …), time / atmosphere (slow motion, rain,
neon lighting, …), and special effects (match cut, time-lapse,
infrared look, …). Checked terms are added to the prompt as
`CAMERA:` / `EFFECTS:` lines.

- Shot size, movement, lighting and effect categories allow multiple
  choices (shot sizes transition in selection order, e.g. extreme wide
  → product close-up → fingertip extreme close-up → eye extreme
  close-up; backlight + rim light can be combined). Other camera
  categories allow one choice each. Click again to clear one, or use
  “Clear” for all. Choices are saved in the browser
- Only selected effects show start/end second and strength
  (subtle / moderate / strong) inputs; blank means throughout, e.g.
  `EFFECTS: 0-2s: slow motion; 3-5s: anamorphic lens flare (strong); throughout: film grain`
- Human-entered seconds (scene ranges in the idea, effect start/end)
  are locked and preserved exactly through conversion. Effects without
  a human time assignment may be assigned by Ollama to a fitting scene
  interval when the prompt has scene ranges, otherwise they stay
  throughout; the assignment is visible in the final `EFFECTS:` line
- After Japanese-idea → Ollama conversion, the server deterministically
  applies the `CAMERA:` / `EFFECTS:` lines (replacing existing ones),
  regardless of what the conversion returned. Hand-written English
  prompts get the same treatment, without duplication
- With nothing checked, prompts generate exactly as before

### Storyboard mode + project save report (v38)

Turn on "🎞 Storyboard mode" to get cut rows: **drag & drop an image on the left** (click to pick also works; images are optional), write a **short description on the right**, an **optional dialogue line (may be empty; when filled it is embedded in the prompt as exact Japanese speech for that cut, and cuts left empty have no speech)**, plus optional seconds (blank = auto-split), then "✨ Convert to prompt" builds the generation prompt from the cut list + cinema choices (optional Ollama polish, or direct conversion from the descriptions). Check or edit the prompt, then generate with the normal "▶ Generate" button; the first cut image becomes the IN-frame candidate and all cut images are passed as references (max 8 images, max 12 cuts).

"💾 Project save report" stores prompt / cinema choices / IN & OUT frames / references / storyboard / seed / seconds / conversion model / settings / generation results under `projects/<id>/` so the same video can be made again (survives server restarts). Loading a project restores every setting and image for same-seed regeneration. `report.md` records reproduction steps, settings, the storyboard table, SHA256 of image assets, results and the final prompt, and can be downloaded from the UI.

### Extend (generate continuation) + segment join (v60)

Select a finished video in the OUTPUT MONITOR and press
**“▶ Generate continuation”** in the “🔗 Extend” panel below it. The last
stable frame of the source video (auto-picked from the final 0.6 s) becomes
the next IN frame, and the prompt (editable), reference images, cinema
choices, duration and voice/SFX settings carry over. **If the source was
made in identity-lock mode, identity lock and the character references carry
over automatically** (“Identity lock carried over” is shown). Internally the
roles are split: last frame = pose / background / camera position,
references = face / hair / outfit. Extending is done from the extend panel in the Output / Queue area. The continuation uses the same person and the same reference images.

- Set **Repeat** to generate that many segments automatically; with
  “Join into one video at the end” ON they are joined into a single mp4
  (up to 10 segments total). Joining trims the duplicated first 4 frames of
  each following segment and crossfades 4 frames at each seam
- Segments are kept as a timeline **[1][2][3]…**; each segment can be
  **retaken individually** or removed. Retaking a middle segment marks later
  segments with a dashed border (their seams are stale)
- A **seam QC score** is shown per segment (frame difference, color
  difference and edge ratio across the seam, corrected by the segment's own
  motion level). Only segments below 70 are flagged “Retake recommended”
- With “🎞 Use storyboard cuts as segment prompts” ON, each storyboard cut
  description becomes one continuation segment prompt
  (storyboard + extend + per-segment retake + auto-join as one flow)
- Project reports record the segment layout, per-segment prompts, inherited
  settings and seam QC scores

Drift in face, outfit and background accumulates a little with each join.
Carrying the character references into every segment suppresses it, but
identity is not guaranteed forever; the intended workflow is to fix only bad
segments using seam QC and per-segment retake.

### Auto-QC + QC-feedback regeneration (v39/v46)

Finished videos are auto-QC'd under the OUTPUT MONITOR, showing a score and candidate problem ranges (black frames / freeze / sudden changes / face-hand jumps / text-melting / blur). When issues are found, a "Fix direction" line and a "🛠 Regenerate with QC fixes" button appear. Clicking it appends per-issue correction directives (smaller slower movement / sharper focus / stronger no-text / brighter / keep moving / smooth with no sudden changes / include audio) to the original prompt as a fixed English block and queues a regeneration inheriting the original job settings. Choose a new or the same seed; the project report.md also records the source job, QC score and fix directions. QC is candidate detection, not a verdict that something is broken. Use the "◀ Prev / Next ▶" buttons under the video to browse finished videos; each video's QC result is kept and switches with it. After manual browsing, a queued job finishing no longer steals the preview or its QC — jump back with "🆕 Latest ▶".

### Japanese idea → English prompt (Ollama, optional)

A simple instruction such as "she waves with a smile in a maid café and
winks at the end, slow camera push-in" is converted by Ollama on the same
PC into a detailed MiniMax H3 English prompt. The result lands in an
editable field. Nothing is sent outside; the LLM is unloaded from VRAM
when generation starts. Without Ollama, write English prompts directly.
Conversion quality depends on the LLM you use.

Prompt tips: write actions in time order, one action per shot; keep the
camera fixed or slowly pushing in (fast subject motion plus a big camera
orbit melts faces, hands and hair); be explicit about which reference is
who; and add on-screen text/logos in post rather than in generation.

### Queue and behaviour while generating

- Up to 20 waiting jobs, FIFO. Refreshing the browser does not stop
  generation (the server owns the jobs). Only the 5 newest past jobs are
  shown; older ones are folded away (expandable via button). Restarting
  the server clears submitted jobs (history & queue); finished files
  already copied to the save folder remain. Finished videos/images appear
  in the OUTPUT MONITOR automatically (switching to the newest completion);
  click a finished job card to show it in the monitor instead.
- If ComfyUI or another tela is busy, your job waits its turn instead of
  fighting for the GPU. The system panel shows GPU / VRAM (whole GPU) / temperature
  with roughly the last two minutes of history.
- Reference point (RTX 4070 Ti): 1024×576, ~5.2 s ≈ 130 s. Running other
  GPU work at the same time (training, another render, a resident LM
  Studio model) can make it several times to ~10× slower — check the
  graphs and other processes first if it feels abnormally slow.

### Upscaling (Real-CUGAN)

From a finished job card's "⬆ Upscale" button, or the output panel, videos
and images can be upscaled with Real-CUGAN (MIT, anime-tuned) at
2x / 3x / 4x / FHD cap (long edge 1920). Video is split into frames,
batch-upscaled and re-encoded automatically.

![Upscale before / after](docs/upscale_before_after.jpg)

Measured 2026-12-20 on an RTX 4070 Ti while generation was also running:
1024×576 → 2048×1152 image in ~5 s; a 12-frame video batch plus NVENC
re-encode succeeded. Upscaling raises resolution; it does not repair hands
or faces that already broke during generation.

### Themes and languages

- 5 themes: Mio (animated character — blinks, smiles and lip-syncs at
  random intervals), Cyber (no character), Light, Pastel, Noir, switched
  from the gear button and saved in the browser. Non-Mio themes also use
  plain UI wording.
- 12 languages: Japanese, English, 简体中文, 繁體中文, 한국어, Español,
  Français, Deutsch, Português, Русский, العربية (RTL), हिन्दी, with
  browser-language auto-detection and `?lang=es`-style URL override.
  Changing language never changes generation settings.

### Common problems

- **Abnormally slow** — another GPU job is probably competing. If VRAM is
  nearly full in the system panel, stop or wait for the other work.
- **Out of memory right at generation start** — this happens when ComfyUI
  models stay resident in VRAM even with an empty queue. Since v23, the
  console automatically asks idle ComfyUI instances (default 8188/8189) to
  unload their models before generating (busy instances are left alone),
  and error messages include the tail of the tela log.
- **Model not found** — check the System panel model list; missing files
  can be auto-downloaded there. Pointing `TELA_MODELS` at an existing
  ComfyUI models folder is fine.
- **Ollama conversion fails** — generation still works without Ollama;
  write the English prompt directly, or start Ollama and pull a model.
- **Face changes / hands break** — use identity lock with reference #1 as
  the character, keep motion small and slow, restrain the camera, and
  re-roll the seed if a take is broken.
- **30 s falls apart** — allowed, but long takes destabilise toward the
  end. Shorter cuts joined in editing are more reliable.

### Out of scope

Still-image generation (H3-Image / Ideogram) and fine sampler control
are not in this UI; use the official tela CLI or the fuller UIs above.
Windows is assumed (launcher batch files, save-folder picker); the server
itself is Python standard library only, but other OSes are unverified.

### Features

- IN/OUT frame (optional) + up to 8 reference images + 1 reference video (V2V motion trace)
- 1–30 s duration (24 fps; longer = more GPU time and breakup risk)
- Identity-lock mode (face / hair / body fixed from reference #1)
- Job queue (max 20 waiting, FIFO; past jobs show newest 5 with older ones folded, restart clears history & queue)
- Simple Japanese idea → detailed English prompt via a local Ollama LLM (optional)
- Upscale with Real-CUGAN (MIT, anime-tuned): 2x / 3x / 4x / FHD cap (long edge 1920)
- VRAM budget is fixed at 8GB
- Real-time GPU / CPU / RAM / VRAM (whole GPU) graphs + generating indicator
- Multi-GPU selection: pick the GPU used for generation in the System panel
  (graphs follow the selection; saved in browser + project)
- Automatic model download: the System panel shows the 7 required model
  files (~66 GB total) and downloads only the missing ones from the
  official sources (Comfy-Org/MiniMax-H3, lightx2v/Minimax-h3-Turbo)
  with resume, size + SHA256 verification (access key required)
- Save-folder picker (Explorer-style)
- 5 themes (Mio / Cyber / Light / Pastel / Noir) behind the gear button;
  Mio blinks, smiles and lip-syncs
- 12 UI languages

### Requirements (download each yourself)

This UI alone cannot generate. Model weights and LLMs are **not** bundled.

- Windows PC + NVIDIA GPU (8 GB+ VRAM recommended)
- Python 3.10+ (standard library only, no pip installs)
- tela itself: https://github.com/sfumato-ai/tela
- MiniMax H3 weights + turbo LoRAs (exact filenames above; missing files can be auto-downloaded from the UI)
- ffmpeg / ffprobe on PATH
- Real-CUGAN ncnn-vulkan (only for upscaling):
  https://github.com/nihui/realcugan-ncnn-vulkan/releases
- Ollama + a Japanese-conversion LLM (optional; without it, write English prompts directly)

ComfyUI does not need to be installed — you only need the model files
(point `TELA_MODELS` at an existing ComfyUI models folder if you have one).

### Install

1. Install tela itself. The official instructions use the PowerShell
   one-liner
   `irm https://raw.githubusercontent.com/sfumato-ai/tela/main/install.ps1 | iex`,
   which runs a script straight from the network; Microsoft Defender
   may flag that form as `Trojan:Win32/Commando.C!ml`. This README
   recommends saving the script, inspecting it, and only then running it:

   ```powershell
   # 1) Save the installer as a file (do not run it yet)
   Invoke-WebRequest -Uri https://raw.githubusercontent.com/sfumato-ai/tela/main/install.ps1 -OutFile .\install.ps1

   # 2) Inspect it (download URLs, install location, what it runs)
   notepad .\install.ps1
   Get-FileHash .\install.ps1 -Algorithm SHA256

   # 3) Run it once you are satisfied
   Unblock-File .\install.ps1
   .\install.ps1
   ```

   If the execution policy blocks it, and only after inspecting the
   script, use `powershell -ExecutionPolicy Bypass -File .\install.ps1`.
   Either way, confirm the source is the official
   [sfumato-ai/tela](https://github.com/sfumato-ai/tela) repository
   before running anything.
2. Put the weights and LoRAs in your models folder (or auto-download the missing ones from the UI after launch).
3. Download this repository and set paths via environment variables
   (see `config.example.bat` and the table above).
4. Double-click `launch_tela_generation_console.bat`
   (starts the server if needed and opens http://127.0.0.1:8766/).
5. Enter the access key auto-generated on first run (`key.txt`) in the UI.

### Security (downloads and execution)

- **The console never downloads executable code.** There is no path
  that fetches and runs exe / dll / ps1 / py files from the network.
  The launcher (`launch_tela_generation_console.bat`) only runs the
  bundled `launch_tela.ps1`; it does not fetch code from the network.
- **The only network downloads are model weights:** the 7 required
  model files (`.safetensors`, ~66 GB total) from the fixed official
  sources (Comfy-Org/MiniMax-H3, lightx2v/Minimax-h3-Turbo).
  `.safetensors` is a data format and cannot carry arbitrary code.
- **Downloads start only when you press the button** in the System
  panel (access key required); nothing downloads automatically.
  Files are saved as `.part` first and only moved into place after
  size + SHA256 verification passes; files that fail verification
  are deleted.
- You can also place the weights in the models folder manually and
  never use the download feature.
- For the tela installer itself, follow the save → inspect → run
  procedure above. The `irm ... | iex` form is prone to antivirus
  detection even when the installer is the official one.

### Notes

- Default bind is `127.0.0.1`. If you expose it on LAN/Tailscale via
  `TELA_UI_BIND`, keep the access key private: the save-folder and
  folder-picker features are file-write / directory-listing paths.
- Refreshing the browser does not stop generation.
- Reference point: 1024×576, ~5.2 s ≈ 130 s on an RTX 4070 Ti.
- Upscale measured 2026-12-20: 1024×576 → 2048×1152 image in ~5 s;
  12-frame video batch + NVENC re-encode succeeded.

### License

- UI code: MIT ([LICENSE](LICENSE))
- Mio character images (icon / background / expressions): **not** MIT.
  All rights reserved by the author; see [ASSETS.md](ASSETS.md).
  Use a non-character theme if you don't want the character.
- tela itself: BUSL-1.1 (licensor: ScrapeGraphAI Inc. d/b/a Sfumato AI).
  Non-production use is permitted. Production use without a commercial
  license is permitted for personal/non-commercial individuals,
  accredited academic / non-profit research, or individuals/entities
  with Total Finances (highest of TTM gross revenue, cumulative external
  funding, or annual operating budget, affiliates consolidated) strictly
  under USD 1M. White-label / managed hosting for a >= USD 1M third party
  and standalone general-purpose hosted inference APIs competing with the
  licensor are excluded and need a commercial license (60-day grace period
  if you grow past USD 1M during authorized use). Change Date for this
  release is 2030-12-07, after which that version becomes Apache-2.0.
  No trademark/logo rights are granted; "Tela" and related marks belong
  to Sfumato AI. This project uses the name only to describe
  compatibility and is not affiliated with or endorsed by Sfumato AI.
  tela is not bundled or redistributed here; obtain it with its
  [official LICENSE](https://github.com/sfumato-ai/tela/blob/main/LICENSE).
  Commercial licensing: [ENTERPRISE.md](https://github.com/sfumato-ai/tela/blob/main/ENTERPRISE.md)
  (enterprise@scrapegraphai.com).
- Real-CUGAN: MIT (Copyright (c) 2019 nihui), not bundled.
- Orbitron font (digits/% subset embedded for the progress percentage):
  SIL Open Font License 1.1 ([ORBITRON_OFL.txt](ORBITRON_OFL.txt)); commercial use and bundling permitted.
- ffmpeg / Ollama: not bundled; the UI only calls user-installed copies.
  ffmpeg is LGPL-2.1-or-later (some builds include GPL components);
  Ollama and each LLM follow their own licenses.
- Model weights, LoRAs and LLMs are not bundled and are not covered by
  the tela license; follow each upstream license, especially before
  commercial or monetized use.
- See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the full
  third-party summary. The above is a summary, not legal advice; each
  official license text prevails.

## v61 EXTEND EXTERNAL SOURCE + REF ACCUMULATE (2026-12-20)

- 延長パネルに外部動画素材のドラッグ＆ドロップ入口を追加。Telaで
  生成していない動画（mp4 / webm / mov / mkv / m4v）でも、ドロップ
  またはクリック選択で延長元として登録され、OUTPUT MONITORに表示
  されます。尺・解像度を表示し、読めない形式はエラーになります。
  最後の安定フレームから「次の動き」プロンプト・繰り返し・シード・
  自動結合で続きを生成でき、区間タイムライン・継ぎ目QC・結合は
  既存延長と同じ経路です。01側の参照画像・人物強化設定があれば
  引き継ぎ、参照なしでも延長できます。プロジェクト記録には
  外部素材であること（ファイル名・尺・解像度）が残ります。
- 参照画像（最大8枚）とV2Vキャラ画像は、1枚ずつ追加ドラッグ／
  選択で積み上がるようになりました（最大8枚、サムネイルに枚数
  表示、×ボタンで個別削除）。
- 延長行（繰り返し・シード・自動結合）の文字重なりを修正し、
  待機時に生成％表示が残らないようにしました。
- 01入力素材側の「続きも人物固定で繋ぐ」チェックは削除し、
  延長は出力・キュー側の延長パネルに一本化しました。延長時の
  人物強化・参照画像の自動引き継ぎは維持されます。
- 絵コンテのカットを区間プロンプトにする時、各カットのセリフ
  （話者・声の説明・開始秒）も対応区間へ公式形式で入り、空欄カットは
  喋りません。音声は自動ON、区間セリフはプロジェクト記録に残ります。

### English

- The extend panel now accepts external video files by drag & drop
  (or click): mp4 / webm / mov / mkv / m4v, even if not made with
  Tela. The clip is registered as the extension source, shown in
  OUTPUT MONITOR with duration and resolution, and can be continued
  with the same prompt / repeat / seed / auto-join flow, segment
  timeline, seam QC and joining. Reference images and identity-lock
  settings from the input panel carry over when present; extending
  without references also works.
- Reference images (max 8) and V2V character images now accumulate
  one by one by drag or selection, with counts on thumbnails and
  per-image removal.
- Fixed overlapping text in the extend row and a stale percent
  display remaining while idle. The input-panel identity-chain
  checkbox was removed; extending lives in the Output / Queue panel.
- When storyboard cuts become extend segments, each cut's dialogue
  (speaker, voice description, start second) is inserted into its
  segment in the official format, unaltered by Ollama conversion.
  Cuts with no dialogue stay silent, voice audio turns on
  automatically, and segment dialogue is kept in the project report.

## v62 マルチLoRA詳細設定 (2026-12-22)

- 設定（歯車）の「詳細設定（マルチLoRA）」をONにすると、生成画面
  下部にマルチLoRAパネルが表示されます。OFFの時は従来通りの生成です。
- LoRAを最大8本まで同時に適用でき、強度は-2.0〜2.0（マイナス指定可）、
  有効／無効の切り替えと並べ替えができます。Turbo LoRAは別枠で
  常時適用されます。
- 組み合わせはプリセットとして保存・呼び出し・削除できます
  （サーバー側に保存され、再起動後も残ります）。
- 現在のモード（通常=FL2VA／人物強化・V2V=Ref2VA）と互換性のない
  LoRAはグレーアウトされ、理由が表示されます。判定できないものは
  「不明」表示で選択可能です。

### English

- Turning on "Advanced settings (multi-LoRA)" in the gear settings shows
  a multi-LoRA panel at the bottom of the generation screen. With it OFF,
  generation behaves exactly as before.
- Up to 8 LoRAs can be applied at once, with strength from -2.0 to 2.0
  (negative values allowed), per-LoRA enable toggles and reordering.
  The Turbo LoRA is applied separately as before.
- Combinations can be saved, loaded and deleted as presets (stored
  server-side, kept across restarts).
- LoRAs incompatible with the current mode (normal = FL2VA, identity /
  V2V = Ref2VA) are greyed out with the reason shown. Ones that cannot
  be classified are marked "unknown" and remain selectable.

## v63 ffmpeg自動探索＋ポート競合フォールバック (2026-12-22)

- ffmpeg／ffprobeを自動探索するようになりました。環境変数
  `TELA_FFMPEG`／`TELA_FFPROBE` → 従来の既定パス → 同梱候補 →
  PATH → ComfyUI同梱imageio-ffmpeg → 一般的な配置場所の順で探し、
  見つからない場合はPATHへの追加か環境変数での指定を案内します。
- ポート8766が他のアプリで使用中の場合、空きポートへ自動で
  フォールバックして起動し、実際のURLを表示します。環境変数
  `TELA_UI_PORT` で希望ポートを指定することもできます。

### English

- ffmpeg / ffprobe are now auto-detected, searched in this order:
  `TELA_FFMPEG` / `TELA_FFPROBE` environment variables, the previous
  default path, bundled candidates, PATH, ComfyUI's bundled
  imageio-ffmpeg, then common install locations. If none is found, a
  message explains how to add it to PATH or set the environment variable.
- If port 8766 is already in use by another app, the server now falls
  back to a free port automatically and prints the actual URL. A
  preferred port can be set with the `TELA_UI_PORT` environment variable.

## v64 ランチャーの実URL確認 (2026-12-22)

- サーバーは実際にバインドしたポートを `tela_ui_runtime.json` に書き出し、`/health` に識別子 `app: tela-generation-console` と実ポートを返す。
- ランチャー (`launch_tela_generation_console.bat` → `launch_tela.ps1`) は実URLを受け取り、`/health` の識別子でTela自身の応答か確認してからブラウザを開く。8766を別アプリが使用中でも、別アプリは開かずTelaのフォールバックポートを開く。
- Windows実機で3パターン検証済み: 通常起動 / Tela起動済み / 別アプリが8766使用中。
- あわせて、Windowsで使用中ポートへbindできてしまう問題を避けるため `allow_reuse_address` を無効化。

## v64 Launcher actual-URL verification (2026-12-22)

- The server writes its actual bound port to `tela_ui_runtime.json`; `/health` returns `app: tela-generation-console` and the actual port.
- The launcher (`launch_tela_generation_console.bat` -> `launch_tela.ps1`) receives the actual URL and verifies via `/health` that the responder is Tela itself before opening the browser. If another app occupies 8766, that app is never opened; Tela's fallback port is opened instead.
- Verified on Windows in three patterns: normal start / Tela already running / another app occupying 8766.
- Also disabled `allow_reuse_address` so an in-use port is reliably detected on Windows.

## README security guidance update (2026-12-24)

- tela本体インストーラの案内を、`irm ... | iex` の直接実行ではなく
  スクリプトを保存して中身を確認してから実行する手順に改めました
  （Microsoft Defender の `Trojan:Win32/Commando.C!ml` 判定への対応）。
  あわせて、コンソール側は実行ファイルをダウンロードせず、
  モデル重みのみをボタン押下時にSHA256検証付きで取得する旨の
  セキュリティ節を日英で追加しました。コードの変更はありません。

### English

- The tela installer guidance now recommends saving the script,
  inspecting it, and only then running it, instead of piping
  `irm ... | iex` straight into PowerShell (in response to Microsoft
  Defender flagging that form as `Trojan:Win32/Commando.C!ml`).
  A Security section (Japanese / English) was added stating that the
  console downloads no executable code and fetches only model
  weights, on button press, with SHA256 verification.
  No code changes.

## v65〜v69 動画も画像も：画像生成モード追加 (2026-12-24)

- **v65**: 完了後も所要時間を表示（ジョブカード・OUTPUT MONITOR・
  `meta.json`）。進捗推定を実測アンカーに変更し、95%固定表示を廃止。
  推定超過時は「仕上げ中」として経過／推定を併記します。
- **v66**: 画像生成モードを追加。日本語の説明をOllamaで英訳し
  Danbooruタグ＋英文プロンプトへ変換（安全タグ
  safe / sensitive / nsfw 選択可、変換結果は編集可）。
  モデルは Turbo（10ステップ・CFG 1）／Aesthetic（30ステップ・
  CFG 4）／中間マージ（16ステップ・CFG 2）。サイズプリセット＋
  自由指定、ステップ・CFG・シード、LoRA複数（強度付き）。
  生成はComfyUI API経由。モデル一式DLボタン付き（同意チェック後、
  公式配布元から直接取得しSHA256検証、配置済みはスキップ）。
- **v67**: かんたんセットアップ。ComfyUIやモデルを持っていなくても、
  同意チェック＋ボタン1つで公式配布元から取得して生成できる
  状態まで用意します。既存ComfyUIが応答すればそれを使い、
  無ければ公式ComfyUI Windowsポータブル版（NVIDIA、v0.50.0固定、
  SHA256検証）をTelaフォルダ配下へDL・展開・起動し、続けて
  モデル一式を配置します。進捗表示・再試行・空き容量チェック付き。
- **v68**: 参照画像（img2img）に対応。ドラッグ＆ドロップ／選択、
  プレビュー、参照の強さスライダー（denoise 0.3〜0.9）。
- **v69**: 画像モードUIを動画モードと統一（横展開3カラム、
  システムモニター・出力モニター・進捗表示の配置と見た目、
  全テーマでボタンと文字が見える色、サムネイル付き生成履歴）。
- 画像生成モデルには Anima（CircleStone Labs＋Comfy Org）を使用
  します。モデルは非商用ライセンスで、生成画像は商用利用可。
  ComfyUIはGPLv3です。どちらもTelaには同梱・再配布せず、
  利用者操作で公式配布元から直接取得します。
  入手先: https://huggingface.co/circlestone-labs/Anima
- 既定バインドアドレスを `127.0.0.1` に変更しました
  （環境変数 `TELA_UI_BIND` で変更可）。

### English

- **v65**: Elapsed time stays visible after completion (job card,
  OUTPUT MONITOR, `meta.json`). Progress estimation now uses
  measured anchors; the fixed 95% display is gone. When the estimate
  is exceeded, the UI shows a finishing state with elapsed/estimate.
- **v66**: Image generation mode. A Japanese idea is translated by
  Ollama into Danbooru tags plus an English prompt (safety tag:
  safe / sensitive / nsfw; result stays editable). Models: Turbo
  (10 steps, CFG 1) / Aesthetic (30 steps, CFG 4) / Mid merge
  (16 steps, CFG 2). Size presets plus custom size, steps / CFG /
  seed, multiple LoRAs with strengths. Generation runs through the
  ComfyUI API. A one-click model download button fetches the model
  set from the official source after a consent checkbox, with
  SHA256 verification; existing files are skipped.
- **v67**: Easy setup. Even without ComfyUI or the models installed,
  one button (after a consent checkbox) fetches everything from the
  official sources and leaves the app ready to generate. A running
  ComfyUI is reused; otherwise the official ComfyUI Windows
  portable build (NVIDIA, pinned v0.50.0, SHA256-verified) is
  downloaded under the Tela folder, extracted, launched, and the
  model set is installed. Progress, retry, and a free-space check
  are included.
- **v68**: Reference image (img2img) support: drag & drop / file
  picker, preview, and a reference-strength slider
  (denoise 0.3-0.9).
- **v69**: Image-mode UI aligned with video mode (three-column
  flow, system monitor / output monitor / progress placement and
  styling, readable button colors in every theme, thumbnail
  generation history).
- Image generation uses Anima (CircleStone Labs + Comfy Org).
  The model is under a non-commercial license; outputs may be used
  commercially. ComfyUI is GPLv3. Neither is bundled or
  redistributed with Tela; both are fetched directly from their
  official sources by user action.
  Source: https://huggingface.co/circlestone-labs/Anima
- The default bind address is now `127.0.0.1`
  (override with the `TELA_UI_BIND` environment variable).

## v70 激しい動き補正（Smooth-Derope） (2026-12-25)

- **v70**: 動画モードに「激しい動き補正（Smooth-Derope）」
  チェックボックスを追加（既定OFF、設定は保持されます）。
  ONにすると生成後に2倍スロー化→3ステップ・denoise 0.35で
  再描画→元の速さへ復元し、回転など激しい動きで輪郭が
  溶ける崩れを抑えます。時間は約2倍かかります。補正前の
  動画は `output_derope_before.mp4` として残ります。
  15秒などフレーム数が量子化条件に合わない場合も、末尾
  パディングで補正が失敗しないよう修正済みです。
- ジョブカードのログ欄が、2秒ごとの再描画で勝手に畳まれる
  不具合を修正しました。開いたログは自分で閉じるまで
  開いたままになります。

### English

- **v70**: Added a "Smooth-Derope" checkbox to video mode
  (off by default, setting is remembered). When on, the result
  is slowed to half speed, redrawn in 3 steps at denoise 0.35,
  then restored to the original speed, reducing outline melting
  in fast motion such as spins. It roughly doubles the time.
  The pre-correction video is kept as
  `output_derope_before.mp4`. End padding keeps the correction
  working at lengths such as 15 seconds where the frame count
  does not meet the quantization condition.
- Fixed job-card log panels collapsing on their own during the
  2-second refresh; an opened log now stays open until you
  close it.
