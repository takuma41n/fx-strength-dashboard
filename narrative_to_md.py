"""narrative.json を Obsidian 用ノート（briefs/YYYY-MM-DD_FX見立て.md）に書き出す。

ダッシュボードは narrative.json を表示するが、JSON は Obsidian の保管庫からは読めず、
上書きされるので履歴も残らない。見立てを更新するたびにこのスクリプトを回し、
日付ごとの Markdown として保管庫に積み上げる。あわせて FX_ホーム.md の履歴一覧にリンクを足す。

    python3 narrative_to_md.py            # narrative.json → briefs/<as_of>_FX見立て.md
    python3 narrative_to_md.py --force    # 既存ノートを上書き（出典など手で足した部分は消える）

出典（URL）は narrative.json に入っていないので、生成後にノート末尾の「## 出典」へ手で追記する。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = ROOT / "FX_ホーム.md"
BRIEFS = ROOT / "briefs"
MARKER = "<!-- briefs -->"
VIEW_LABEL = {"up": "▲ 上方補正", "down": "▼ 割り引く", "neutral": "補正なし"}
ORDER = ["USD", "EUR", "JPY", "GBP", "AUD", "CHF"]


def cell(text: str) -> str:
    return text.replace("|", "｜").replace("\n", " ")


def render(n: dict, scores: dict) -> str:
    cur = scores.get("currencies", {})
    adjusted = [c for c in ORDER if n["currencies"].get(c, {}).get("view") != "neutral"]
    lines = [
        "---",
        "type: fx-brief",
        f"as_of: {n['as_of']}",
        f"based_on: {n['based_on']}",
        f"adjusted: [{', '.join(adjusted)}]",
        "tags: [FX, 見立て]",
        "---",
        f"# FX見立て {n['as_of']}",
        "",
        f"機械スコアの基準日 {n['based_on']}"
        + (f"／レジーム {scores['regime']['label']} {scores['regime']['value']:+.2f}" if "regime" in scores else "")
        + "。ホーム：[[FX_ホーム]]",
        "",
        "## 全体",
        n["summary"],
        "",
        "## 通貨別（view は機械スコアとの差分）",
        "| 通貨 | 機械 | 前週 | 見立て | メモ |",
        "|---|---|---|---|---|",
    ]
    for c in sorted(ORDER, key=lambda c: -cur.get(c, {}).get("score", 0)):
        info = n["currencies"][c]
        s = cur.get(c, {})
        sc = f"{s['score']:+.1f}" if "score" in s else "-"
        d5 = f"{s['d5']:+.1f}" if "d5" in s else "-"
        lines.append(f"| {c} | {sc} | {d5} | {VIEW_LABEL[info['view']]} | {cell(info['note'])} |")

    pairs = scores.get("pairs", {})
    if pairs:
        lines += ["", "## ペア（機械）", "| ペア | 方向 | スコア差 | 確信度 | 乖離 | 価格 |", "|---|---|---|---|---|---|"]
        for name, p in pairs.items():
            lines.append(
                f"| {name} | {p['bias_label']} | {p['score']:+.1f} | {p['conviction']:.2f} "
                f"| {p['divergence']:+.2f} | {p.get('price', '-')} |"
            )

    lines += ["", "## 注目日程", "| 日付 | 通貨 | イベント | メモ |", "|---|---|---|---|"]
    for w in n["watch"]:
        lines.append(f"| {w['date']} | {w['ccy']} | {cell(w['event'])} | {cell(w.get('note', ''))} |")

    if n.get("caveat"):
        lines += ["", "## 自信のない点", n["caveat"]]
    lines += ["", "## 出典", ""]
    return "\n".join(lines)


def link_home(name: str, as_of: str) -> bool:
    if not HOME.exists():
        print(f"警告: {HOME.name} がないのでリンクを追記できない")
        return False
    text = HOME.read_text(encoding="utf-8")
    link = f"- [[{name}]]"
    if link in text:
        return False
    if MARKER not in text:
        print(f"警告: {HOME.name} に {MARKER} がないのでリンクを追記できない")
        return False
    text = text.replace(MARKER, f"{MARKER}\n{link}", 1)
    text = re.sub(r"^updated: .*$", f"updated: {as_of}", text, count=1, flags=re.M)
    HOME.write_text(text, encoding="utf-8")
    return True


def main() -> int:
    force = "--force" in sys.argv
    n = json.loads((ROOT / "narrative.json").read_text(encoding="utf-8"))
    scores = json.loads((ROOT / "data.json").read_text(encoding="utf-8")).get("scores", {})
    if scores.get("as_of") != n["based_on"]:
        print(f"注意: data.json の基準日 {scores.get('as_of')} と narrative の based_on {n['based_on']} が違う。"
              "機械スコア欄は data.json の現在値で埋まる")
    name = f"{n['as_of']}_FX見立て"
    BRIEFS.mkdir(exist_ok=True)
    out = BRIEFS / f"{name}.md"
    if out.exists() and not force:
        print(f"{out.relative_to(ROOT)} は既にある（上書きは --force）")
    else:
        out.write_text(render(n, scores), encoding="utf-8")
        print(f"書き出し: {out.relative_to(ROOT)}")
    if link_home(name, n["as_of"]):
        print(f"{HOME.name} にリンクを追記")
    return 0


if __name__ == "__main__":
    sys.exit(main())
