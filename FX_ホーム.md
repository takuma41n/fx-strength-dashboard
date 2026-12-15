---
type: hub
updated: 2026-12-15
tags: [FX, ホーム]
---
# FX通貨強弱 ホーム

USD / EUR / JPY / GBP / AUD / CHF の6通貨を市場データ（金利・株・VIX・商品の値動き）からスコア化し、メイン7ペアの**方向性**（スイング：数日〜2週間）を出すダッシュボード。売買シグナルではなく、今どの通貨に何が効いているかを整理するためのもの。**方向を当てる優位性は確認されていない**（[[検証メモ]]）。

- ダッシュボード（FX）：https://takuma41n.github.io/fx-strength-dashboard/
- ダッシュボード（金・銀・WTI）：https://takuma41n.github.io/fx-strength-dashboard/commodities.html
- 設計・データソース・ハマりどころの詳細：`README.md`（GitHub：takuma41n/fx-strength-dashboard）
- これまでの検証と、不採用にした改善案：[[検証メモ]]

## 2つのレイヤー
| レイヤー | 中身 | 更新 |
|---|---|---|
| 機械スコア（`data.json`） | 金利（10年）・リスクレジーム・固有要因の柱を z-score 化した相対スコア | GitHub Actions が平日に1日3回（7:17 / 13:40 / 20:23 JST 設定。GitHub 側で数時間〜1日遅れることがある） |
| Claude の見立て（`narrative.json`） | 中銀スタンス・要人発言・介入警戒など、数値化できない材料による**機械との差分** | Claude Code で `/fx-brief`（「ダッシュボードを更新して」でも可） |

**機械スコアは手で書き換えない。** 見立ての `view` は感想ではなく機械との差分で、機械と同意見なら「補正なし」。

## 使い方
- このフォルダで Claude Code を起動して `/fx-brief`。見立てを書いて検査・push し、下の履歴に1本ノートを足す。
- ノートだけ作り直す：`python3 narrative_to_md.py --force`

## 見立ての履歴（新しい順）
<!-- briefs -->
- [[2026-12-15_FX見立て]]
- [[2026-12-14_FX見立て]]
- [[2026-12-11_FX見立て]]
- [[2026-12-10_FX見立て]]
- [[2026-12-08_FX見立て]]
- [[2026-12-07_FX見立て]]
