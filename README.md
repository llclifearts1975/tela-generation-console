# Tela Generation Console

[日本語](#日本語) / [English](#english)

![icon](tela_generation_console_icon.png)

## 日本語

tela（MiniMax H3）用のローカル動画生成コンソールです。ComfyUIのノードを
繋いだり、エージェントに最適化させたりするのが面倒な人向けに、
「最初／最後フレーム＋参照画像＋プロンプト」を入れるだけで生成できる
ブラウザUIを用意しました。

### できること

- 最初フレーム／最後フレーム（任意）＋参照画像 最大8枚＋参照動画1本（V2V動きトレース）
- 1〜30秒指定（24fps換算。長いほどGPU時間と破綻リスクが増えます）
- 人物固定モード（参照1枚目で顔・髪・体型を固定）
- 生成キュー（待ち最大20件、FIFO、サーバー再起動後も復元）
- 日本語の簡単な指示 → OllamaのローカルLLMで英語プロンプトへ変換（任意）
- アップスケール：Real-CUGAN（MIT、アニメ向け）で動画／画像を2x・3x・4x・
  FHD上限（長辺1920）。完了ジョブカードの「⬆ アップスケール」からも実行可
- GPU／CPU／RAM／VRAMのリアルタイムグラフ＋生成中表示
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
| MiniMax H3 モデル重み（下記ファイル名） | 必須 | 各自ダウンロード |
| turbo LoRA（下記ファイル名） | 必須 | 各自ダウンロード |
| ffmpeg / ffprobe | 必須 | https://ffmpeg.org/ （PATHに通す） |
| Real-CUGAN ncnn-vulkan | アップスケール時のみ | https://github.com/nihui/realcugan-ncnn-vulkan/releases |
| Ollama + 日本語変換用LLM | 任意 | https://ollama.com/ |

モデルフォルダ（`TELA_MODELS`）に置くファイル名（コードが固定参照します）:

- `minimax_h3_fl2va_pruned_int8_convrot.safetensors`
- `minimax_h3_ref2va_pruned_int8_convrot.safetensors`
- `minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors`
- `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`

ComfyUIがインストールされていなくても、モデルファイルさえあれば使えます
（既存ComfyUIのモデルフォルダを `TELA_MODELS` で指してもOK）。
Ollamaは無くても英語プロンプト直書きで生成できます。入れると
日本語の簡単な指示から詳細な英語プロンプトへ変換でき、精度が上がります。

### インストール

1. tela公式の手順で tela 本体を導入する
2. モデル重みとLoRAをモデルフォルダに置く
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
- tela本体: BUSL-1.1。総財務（売上・累計調達・年間予算の最大値）100万ドル未満の
  個人・法人は本番利用無料。それ以上、またはホスト型推論APIとして提供する場合は
  商用ライセンスが必要です。2030-12-07にApache-2.0へ移行します。
  「Tela」の名称・ロゴは公式（sfumato-ai）のものです。
- Real-CUGAN: MIT（Copyright (c) 2019 nihui）。同梱せず公式リリースへ誘導しています。
- モデル重み・LoRA・LLMはそれぞれのライセンスに従ってください。同梱していません。

---

## English

A local video-generation console for tela (MiniMax H3). For people who find
wiring ComfyUI nodes — or having an agent optimize them — too much hassle:
just drop in first/last frames, reference images and a prompt, and generate.

### Features

- First/last frame (optional) + up to 8 reference images + 1 reference video (V2V motion trace)
- 1–30 s duration (24 fps; longer = more GPU time and breakup risk)
- Identity-lock mode (face / hair / body fixed from reference #1)
- Job queue (max 20 waiting, FIFO, restored after server restart)
- Simple Japanese idea → detailed English prompt via a local Ollama LLM (optional)
- Upscale with Real-CUGAN (MIT, anime-tuned): 2x / 3x / 4x / FHD cap (long edge 1920)
- Real-time GPU / CPU / RAM / VRAM graphs + generating indicator
- Save-folder picker (Explorer-style)
- 5 themes (Mio / Cyber / Light / Pastel / Noir) behind the gear button;
  Mio blinks, smiles and lip-syncs
- 12 UI languages

### Requirements (download each yourself)

This UI alone cannot generate. Model weights and LLMs are **not** bundled.

- Windows PC + NVIDIA GPU (8 GB+ VRAM recommended)
- Python 3.10+ (standard library only, no pip installs)
- tela itself: https://github.com/sfumato-ai/tela
- MiniMax H3 weights + turbo LoRAs (exact filenames in the Japanese section above)
- ffmpeg / ffprobe on PATH
- Real-CUGAN ncnn-vulkan (only for upscaling):
  https://github.com/nihui/realcugan-ncnn-vulkan/releases
- Ollama + a Japanese-conversion LLM (optional; without it, write English prompts directly)

ComfyUI does not need to be installed — you only need the model files
(point `TELA_MODELS` at an existing ComfyUI models folder if you have one).

### Install

1. Install tela following its official instructions.
2. Put the weights and LoRAs in your models folder.
3. Download this repository and set paths via environment variables
   (see `config.example.bat` and the table above).
4. Double-click `launch_tela_generation_console.bat`
   (starts the server if needed and opens http://127.0.0.1:8766/).
5. Enter the access key auto-generated on first run (`key.txt`) in the UI.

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
- tela itself: BUSL-1.1 (free production use under USD 1M total finance;
  commercial license otherwise / for hosted inference APIs; Apache-2.0 from 2030-12-07).
  The "Tela" name and logo belong to sfumato-ai.
- Real-CUGAN: MIT (Copyright (c) 2019 nihui), not bundled.
- Model weights, LoRAs and LLMs follow their own licenses; not bundled.
