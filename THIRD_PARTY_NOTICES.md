# Third-party notices / 第三者ライセンス表示

This repository is an unofficial, independent user-interface layer.
Except for the Orbitron font subset noted below, it does **not** bundle,
redistribute, or modify any of the third-party software or model weights listed below. Each item must be obtained by
the user from its official source and used under its own license.
The summaries here are for convenience only and are not legal advice;
the official license text of each project prevails.

本リポジトリは非公式の独立したUI層です。下記の第三者ソフトウェアや
モデル重みを同梱・再配布・改変していません。各自が公式配布元から
取得し、それぞれのライセンスに従って使用してください。以下の要約は
便宜上のもので法的助言ではなく、公式ライセンス文が優先します。

## tela (sfumato-ai/tela) — BUSL-1.1

- Official repository: https://github.com/sfumato-ai/tela
- Official license: https://github.com/sfumato-ai/tela/blob/main/LICENSE
- Commercial licensing: https://github.com/sfumato-ai/tela/blob/main/ENTERPRISE.md
  (contact: enterprise@scrapegraphai.com)
- Licensor: ScrapeGraphAI Inc. (d/b/a Sfumato AI)
- License: Business Source License 1.1 (BUSL-1.1)

Summary of the Additional Use Grant in the official LICENSE
(read the official text for the binding terms):

- Non-production use (evaluation, PoC, benchmarking) is permitted.
- Production use without a commercial license is permitted if you are
  (a) an individual using it for personal or non-commercial purposes,
  (b) an accredited academic or non-profit research institution using
  it strictly for non-commercial research or education, or
  (c) an individual or legal entity whose Total Finances are strictly
  less than USD 1,000,000. "Total Finances" is the highest of
  trailing-twelve-month / most recent fiscal year gross revenue, total
  cumulative external funding raised, or annual operating budget,
  consolidated across you and your affiliates.
- The free production grant does **not** cover:
  (a) production use on behalf of, or white-label / managed hosting
  for, a third party whose Total Finances are USD 1,000,000 or more
  (unless that party holds a commercial license), or
  (b) offering tela primarily as a standalone, general-purpose hosted
  model inference API or managed compute service in direct competition
  with the licensor's hosted services. Embedding tela as an internal
  component of your own end-user application or product is permitted
  under (c) above.
- If your Total Finances reach USD 1,000,000 during authorized
  production use under (c), there is a 60-calendar-day grace period to
  obtain a commercial license or cease production use.
- Change Date: 2030-12-07 for this release (four years from first
  public distribution of a version), after which that version is
  licensed under Apache-2.0. Newer versions have their own Change Date.
- The license grants no right in the licensor's trademarks or logos.
  "Tela" and related names/marks belong to Sfumato AI. This project
  uses the name only to describe compatibility ("for tela") and is not
  affiliated with or endorsed by Sfumato AI.
- If you redistribute tela itself (original or modified), BUSL-1.1
  requires conspicuously displaying its license on each copy. This
  repository does not redistribute tela, so no tela license text is
  included here; obtain it with tela from the official source.
- The tela license covers the tela software only. It grants no rights
  to third-party pretrained model weights, checkpoints, or datasets.

日本語要約（拘束力のある条件は公式LICENSEを確認してください）:

- 非本番利用（評価・PoC・ベンチマーク）は可能です。
- 商用ライセンスなしの本番利用は、(a) 個人の私的・非商用利用、
  (b) 認定学術機関・非営利研究機関の非商用研究・教育、
  (c) 総財務（直近12ヶ月／直近事業年度の総売上、累計外部調達額、
  年間運営予算のうち最大のもの。関連会社合算）が100万米ドル未満の
  個人・法人、のいずれかに当てはまる場合に認められます。
- 次の場合は無料の本番利用許諾の対象外です：
  (a) 総財務100万米ドル以上の第三者のための本番利用、またはその
  第三者向けホワイトラベル／マネージドホスティング（その第三者が
  商用ライセンスを持つ場合を除く）、
  (b) ライセンサーのホスト型サービスと直接競合する、単体の
  汎用ホスト型モデル推論API／マネージド計算サービスとしての提供。
  自社製品の内部コンポーネントとしての組み込みは (c) の範囲で可能です。
- (c) での本番利用中に総財務が100万米ドルに達した場合は、商用
  ライセンス取得または本番利用停止まで60日間の猶予があります。
- Change Date はこのリリースで2030-12-07（各バージョン初回公開から
  4年）で、以降そのバージョンは Apache-2.0 になります。
- 商標・ロゴの権利は付与されません。「Tela」等の名称・マークは
  Sfumato AI のものです。本プロジェクトは互換性説明のためにのみ
  名称を使用しており、Sfumato AI と提携・承認関係にありません。
- tela本体（原版・改変版）を再配布する場合は、各コピーに
  BUSL-1.1 ライセンスを目立つ形で表示する必要があります。
  本リポジトリは tela 本体を再配布していないため、tela の
  ライセンス文は同梱していません。公式配布元で tela と一緒に
  取得してください。
- tela のライセンスは tela ソフトウェアのみが対象で、第三者の
  学習済みモデル重み・チェックポイント・データセットの権利は
  付与されません。

## Model weights and LoRAs (MiniMax H3 etc.) — separate licenses

MiniMax H3 weights (FL2VA / Ref2VA), turbo LoRAs, and any other
checkpoints are **not** bundled and are **not** covered by the tela
license, the MIT license of this UI, or each other. Obtain them from
their official/upstream sources and check each upstream license
(including any commercial-use, attribution, or redistribution terms)
before use, especially for commercial or monetized work.

MiniMax H3 の重み（FL2VA／Ref2VA）、turbo LoRA、その他の
チェックポイントは同梱しておらず、tela のライセンス、本UIのMIT
ライセンスのいずれの対象でもありません。公式・上流の配布元から
取得し、特に商用・収益化利用の前に各上流ライセンス（商用利用・
表示・再配布条件を含む）を確認してください。

## Real-CUGAN (nihui) — MIT

- Official repository: https://github.com/nihui/realcugan-ncnn-vulkan
- License: MIT, Copyright (c) 2019 nihui
- Not bundled. The optional upscaling feature calls a user-installed
  `realcugan-ncnn-vulkan` executable. If you redistribute Real-CUGAN
  binaries or its models, include its copyright and license notice as
  the MIT license requires.

同梱していません。任意のアップスケール機能は、利用者が導入した
`realcugan-ncnn-vulkan` 実行ファイルを呼び出します。Real-CUGAN の
バイナリやモデルを再配布する場合は、MITライセンスの要求どおり
著作権表示とライセンス文を含めてください。

## ffmpeg / ffprobe — not bundled

Not bundled; the UI calls user-installed `ffmpeg` / `ffprobe` from
PATH (or `TELA_FFMPEG` / `TELA_FFPROBE`). ffmpeg is licensed under
LGPL-2.1-or-later, and some builds include GPL components; the exact
terms depend on the build you install. Check your build's license if
you redistribute it.

同梱していません。UIは利用者が導入した `ffmpeg` / `ffprobe` を
呼び出します。ffmpeg は LGPL-2.1 以降で、一部ビルドには GPL
コンポーネントが含まれます。正確な条件は導入するビルドに依存する
ため、再配布する場合はそのビルドのライセンスを確認してください。

## Ollama and local LLMs — not bundled

Not bundled. The optional Japanese-to-English prompt conversion calls
a user-installed Ollama and a user-chosen local LLM. Ollama and each
model (including the default model name shown in the README) have
their own licenses; check them before use or redistribution. The
default model name is only a configuration default, not a
recommendation or a license grant.

同梱していません。任意の日本語→英語プロンプト変換は、利用者が
導入した Ollama と選択したローカルLLMを呼び出します。Ollama と
各モデル（READMEに既定値として書かれたモデル名を含む）には
それぞれのライセンスがあるため、使用・再配布前に確認してください。
既定モデル名は設定の初期値に過ぎず、推奨や権利付与ではありません。

## This UI and character assets

- UI code: MIT — see [LICENSE](LICENSE).
- "Mio" character images and screenshots containing them: not MIT,
  all rights reserved — see [ASSETS.md](ASSETS.md).

## Orbitron font — SIL Open Font License 1.1

- Project: https://github.com/theleagueof/orbitron
- A subset containing only digits and "%" is embedded (base64 woff2) in
  `tela_ui_server.py` for the generation-percentage display.
- Copyright 2018 The Orbitron Project Authors, with Reserved Font Name "Orbitron".
- Licensed under the SIL Open Font License, Version 1.1; full text in
  [ORBITRON_OFL.txt](ORBITRON_OFL.txt). Commercial use and bundling are permitted
  under the OFL terms (the font itself must not be sold on its own).
