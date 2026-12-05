#!/usr/bin/env python3
"""Apple公式の整備済製品ストアから在庫一覧を取得し、入荷・値下げ・売り切れを検知する。

Apple整備済製品ストアの各カテゴリページには window.REFURB_GRID_BOOTSTRAP という
JSONがそのまま埋め込まれており、HTMLの構造解析なしに商品情報を取り出せる。
Amazonと違いこのページは検索結果ではなく在庫の完全なリストなので、
「消えた = 売り切れ」と断定できる点が既存2サイト(電書ポチ・家電ポチ)と大きく違う。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
ITEMS_PATH = ROOT / "data" / "items.json"
STATE_PATH = ROOT / "data" / "item_state.json"
# カテゴリ別の件数を日次で残す。前日比の表示に使う
HISTORY_PATH = ROOT / "data" / "count_history.json"
# この実行で検出した新規入荷だけを一時的に残す。post_to_wordpress.pyが
# 読んだら役目を終えるのでコミット対象に含めない(.gitignore済み)。
# generate_site.pyのarrivals(直近24時間分をまとめて再計算する表示用)とは
# 別物で、こちらは「今回はじめて検出した分」だけを1回きり通知するために使う
NEW_ARRIVALS_PATH = ROOT / "data" / "new_arrivals.json"

JST = datetime.timezone(datetime.timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
# 1カテゴリ1リクエストなので全体でも7リクエスト。それでも間隔は空ける
REQUEST_INTERVAL = 1.0

# 取得自体は成功したのに中身が空・激減している回(tilesのキー名変更、normalizeが
# 全件Noneなど)を検知する歯止め。前回在庫がこの件数以上のカテゴリで、今回が
# 前回の STOCK_DROP_RATIO 未満なら取得不良とみなして中止する。
# homepod のように在庫が数件しかないカテゴリは本当に売り切れで0になり得るので対象外
STOCK_DROP_MIN_PREV = 4
STOCK_DROP_RATIO = 0.5


def fetch_html(slug: str, base_url: str) -> str:
    url = f"{base_url}/jp/shop/refurbished/{slug}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as res:
        return res.read().decode("utf-8", "replace")


def fetch_html_with_retry(slug: str, base_url: str) -> str | None:
    """一時的な失敗で1カテゴリを丸ごと落とさないよう3回試す。

    ここが失敗するとそのカテゴリの商品がすべて欠けた状態になる。
    姉妹サイト(電書ポチ・家電ポチ)の検索と同じだけ粘る
    """
    for attempt in range(3):
        try:
            return fetch_html(slug, base_url)
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ) as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"[warn] {slug}: 取得失敗 ({e})", file=sys.stderr)
    return None


def extract_bootstrap(html: str) -> dict | None:
    """window.REFURB_GRID_BOOTSTRAP のJSONを括弧の対応を数えて切り出す。

    正規表現で終端を探すとJSON内の括弧に引っかかるため、文字列リテラルと
    エスケープを考慮しながら深さを数える。
    """
    m = re.search(r"window\.REFURB_GRID_BOOTSTRAP\s*=\s*", html)
    if not m:
        return None
    i = m.end()
    while i < len(html) and html[i] not in "{[":
        i += 1
    if i >= len(html):
        return None
    begin = i
    depth = 0
    in_str = False
    escaped = False
    while i < len(html):
        c = html[i]
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                break
        i += 1
    try:
        return json.loads(html[begin : i + 1])
    except json.JSONDecodeError:
        return None


def parse_price(tile: dict) -> int | None:
    raw = ((tile.get("price") or {}).get("currentPrice") or {}).get("raw_amount")
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def normalize(tile: dict, category: dict, base_url: str) -> dict | None:
    part = tile.get("partNumber")
    title = tile.get("title")
    if not part or not title:
        return None  # 商品以外のタイルが混ざっていても落ちないように
    price = parse_price(tile)
    if price is None:
        return None

    # productDetailsUrl は fnode= という絞り込みトークンと、日本語を
    # パーセントエンコードした長いスラッグを含む。1URLで300バイト超になり
    # 生成HTMLの大半をURLが占めてしまう。型番だけの短縮形でも
    # 正規URLへ200でリダイレクトされることを確認済みなのでそちらを使う
    # 型番 "FHFA4J/A" が URL の ".../product/fhfa4j/a" に対応する
    url = f"{base_url}/jp/shop/product/{part.lower()}"

    image = ""
    sources = ((tile.get("image") or {}).get("sources")) or []
    if sources:
        image = sources[0].get("srcSet") or ""

    dims = ((tile.get("filters") or {}).get("dimensions")) or {}
    return {
        "part_number": part,
        "title": title,
        "price": price,
        "url": url,
        "image": image,
        "category": category["slug"],
        "category_name": category["name"],
        "shipping": (tile.get("omnitureModel") or {}).get("customerCommitString") or "",
        "model": dims.get("refurbClearModel") or "",
        "year": dims.get("dimensionRelYear") or "",
        "capacity": dims.get("dimensionCapacity") or "",
        "screen": dims.get("dimensionScreensize") or "",
        "color": dims.get("dimensionColor") or "",
        "memory": dims.get("tsMemorySize") or "",
    }


def find_stock_drops(
    categories: list[dict],
    state: dict,
    counts: dict[str, int],
    ok_slugs: set[str],
) -> list[tuple[str, int, int]]:
    """取得に成功したのに在庫が激減したカテゴリを (名前, 前回件数, 今回件数) で返す。

    前回件数は state 上で売り切れていない商品の数、今回件数は normalize できた件数。
    """
    prev_counts: dict[str, int] = {}
    for e in state.values():
        if not e.get("sold_out_at"):
            cat = e.get("category")
            prev_counts[cat] = prev_counts.get(cat, 0) + 1
    drops = []
    for cat in categories:
        slug = cat["slug"]
        if slug not in ok_slugs:
            continue
        prev = prev_counts.get(slug, 0)
        now = counts.get(slug, 0)
        if prev >= STOCK_DROP_MIN_PREV and now < prev * STOCK_DROP_RATIO:
            drops.append((cat["name"], prev, now))
    return drops


def load_state() -> dict:
    try:
        raw = STATE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    # 既存2サイトでコンフリクトマーカーが混入したままコミットされた事故が
    # 実際に起きたため、CI運用に移す前提で最初から検出しておく
    if "<<<<<<<" in raw or ">>>>>>>" in raw:
        print(
            f"[warn] {STATE_PATH.name} にコンフリクトマーカーが混入しています。"
            "履歴が失われる恐れがあるため中止します",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[warn] {STATE_PATH.name} が壊れています ({e})。中止します", file=sys.stderr)
        sys.exit(1)


def main() -> int:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    base_url = config.get("base_url", "https://www.apple.com")
    categories = config["categories"]

    # 状態ファイルの検証はネットワークに出る前に済ませる。壊れていれば
    # どのみち中止するので、7カテゴリぶんの取得が丸ごと無駄になる
    state = load_state()
    first_run = not state

    items: dict[str, dict] = {}
    ok_slugs: set[str] = set()
    fetched_counts: dict[str, int] = {}
    per_category: list[tuple[str, int]] = []

    for i, cat in enumerate(categories):
        if i:
            time.sleep(REQUEST_INTERVAL)
        html = fetch_html_with_retry(cat["slug"], base_url)
        if html is None:
            continue
        data = extract_bootstrap(html)
        if data is None:
            # Appleが埋め込み構造を変えた場合ここに来る。
            # 全カテゴリで起きたら最後にまとめて異常終了させる
            print(f"[warn] {cat['slug']}: REFURB_GRID_BOOTSTRAP が見つかりません", file=sys.stderr)
            continue

        ok_slugs.add(cat["slug"])
        count = 0
        rejected = 0
        for tile in data.get("tiles") or []:
            item = normalize(tile, cat, base_url)
            if item is None:
                rejected += 1
                continue
            count += 1
            # accessories は homepod 等と品揃えが重複する。先に出た方を採用する
            items.setdefault(item["part_number"], item)
        fetched_counts[cat["slug"]] = count
        if rejected:
            print(
                f"[warn] {cat['slug']}: {rejected}件のタイルを商品として読み取れませんでした"
                f"(読み取れた件数 {count})",
                file=sys.stderr,
            )
        per_category.append((cat["name"], count))

    # 「1件も取れなかった」だけを見ていると、一部のカテゴリだけ失敗した場合に
    # 素通りしてしまう。items.json はそのカテゴリが空のまま書かれ、
    # generate_site.py はそれを唯一の入力としてサイトを作り直すため、
    # セクションが丸ごと消えたページで前回の公開内容を上書きしてしまう。
    # count_history.json にも欠けた件数が残り、翌日の前日比が嘘になる
    failed = [c for c in categories if c["slug"] not in ok_slugs]
    if failed:
        stocked = {
            e.get("category") for e in state.values() if not e.get("sold_out_at")
        }
        lost = [c["name"] for c in failed if c["slug"] in stocked]
        if lost:
            print(
                f"[error] 在庫のあるカテゴリの取得に失敗しました: {' / '.join(lost)}。"
                "欠けたサイトで前回の公開内容を上書きしないよう中止します",
                file=sys.stderr,
            )
            return 1

    # 取得は成功したが中身が空・激減しているカテゴリ。bootstrap はあるのに
    # tiles が空、キー名変更、normalize が全件 None などで起きる。素通りすると
    # そのカテゴリの在庫が全部「売り切れ」になり、次の回に全部「再入荷」として
    # RSS・feed.json・ネタフル下書き・ntfy に流れてしまう
    if os.environ.get("ALLOW_STOCK_DROP") != "1":
        drops = find_stock_drops(categories, state, fetched_counts, ok_slugs)
        if drops:
            detail = " / ".join(f"{n} 前回在庫{p}件→今回{c}件" for n, p, c in drops)
            print(
                f"[error] 在庫が異常に減ったカテゴリがあります(取得は成功): {detail}。"
                "取得不良の疑いがあるため中止します。本当に大量に売り切れた場合は"
                "ALLOW_STOCK_DROP=1 を付けて実行してください",
                file=sys.stderr,
            )
            return 1

    if not items:
        # 空の結果で状態ファイルを上書きすると全履歴が消えるため必ず失敗させる
        print("[error] 1件も取得できませんでした。状態ファイルは更新しません", file=sys.stderr)
        return 1

    now = datetime.datetime.now(JST)
    now_iso = now.isoformat(timespec="seconds")
    today_dt = now.date()
    today = today_dt.isoformat()

    new_arrivals: list[dict] = []
    restocked: list[dict] = []
    price_drops: list[tuple[dict, int]] = []
    price_rises: list[tuple[dict, int]] = []
    new_state: dict[str, dict] = {}

    for part, item in items.items():
        prev = state.get(part)
        if prev is None:
            entry = {
                "first_seen": today,
                # 入荷の窓を24時間で判定するため時刻も持つ。日付だけだと
                # 深夜0時をまたいだ瞬間に入荷が消えてしまう
                "first_seen_at": now_iso,
                "last_seen": today,
                "title": item["title"],
                "category": item["category"],
                "price": item["price"],
                # 価格履歴は後から遡って作れないので初回から必ず残す。
                # 変化があったときだけ追記するので件数は増えにくい
                "price_history": [[today, item["price"]]],
                "sold_out_at": None,
                # 初回実行で一括登録した商品には印を付ける。これが無いと
                # サイト側は「新着の件数が在庫と一致するか」で初回を推測する
                # しかなく、初日の全在庫がnew_arrival_days(7日)の間ずっと
                # 新着候補に残るため、その間ほんとうの新着まで抑制されてしまう
                "baseline": True if first_run else None,
            }
            if not first_run:
                new_arrivals.append(item)
        else:
            entry = dict(prev)
            entry["last_seen"] = today
            entry["title"] = item["title"]
            # カテゴリは初回に決めたものを保つ。accessories は Mac/HomePod などと
            # 品揃えが重複するため、一方の取得が失敗した回に上書きすると
            # 商品の所属カテゴリが実行ごとに揺れてしまう
            entry.setdefault("category", item["category"])
            if prev.get("sold_out_at"):
                restocked.append(item)
                entry["sold_out_at"] = None
                # 再入荷は初検出日(first_seen)が変わらないため、これを
                # 記録しないとサイト側で新着として扱えない
                entry["restocked_at"] = today
                entry["restocked_at_at"] = now_iso
            old_price = prev.get("price")
            if isinstance(old_price, int) and old_price != item["price"]:
                history = list(prev.get("price_history") or [])
                history.append([today, item["price"]])
                entry["price_history"] = history
                if item["price"] < old_price:
                    price_drops.append((item, old_price))
                else:
                    price_rises.append((item, old_price))
            entry["price"] = item["price"]
            entry.setdefault("price_history", [[today, item["price"]]])
        item["since"] = entry["first_seen"]
        new_state[part] = entry

    # 売り切れ判定は取得に成功したカテゴリに限る。取得失敗したカテゴリの商品を
    # 売り切れ扱いにすると、一時的な通信エラーが誤検知として全件に波及する
    sold_out: list[dict] = []
    retention = config.get("state_retention_days", 365)
    dropped = 0
    for part, entry in state.items():
        if part in new_state:
            continue
        entry = dict(entry)
        if entry.get("category") in ok_slugs and not entry.get("sold_out_at"):
            entry["sold_out_at"] = today
            sold_out.append(entry)
        gone = entry.get("sold_out_at")
        if gone:
            try:
                elapsed = (today_dt - datetime.date.fromisoformat(gone)).days
            except (TypeError, ValueError):
                elapsed = 0
            # 売り切れ後も一定期間は残す。再入荷の検知と価格履歴のために必要
            if elapsed > retention:
                dropped += 1
                continue
        new_state[part] = entry

    ITEMS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ITEMS_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.datetime.now(JST).isoformat(timespec="seconds"),
                "count": len(items),
                "items": sorted(items.values(), key=lambda x: (x["category"], -x["price"])),
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    STATE_PATH.write_text(
        json.dumps(new_state, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    # サイト・RSSは初入荷と再入荷を区別せず「入荷」として扱う(買う側の
    # 関心は今あるかどうかであって履歴上の初出ではないため)。下書き投稿の
    # トリガーもそれに合わせ、新規入荷だけでなく再入荷も対象に含める
    NEW_ARRIVALS_PATH.write_text(
        json.dumps(new_arrivals + restocked, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )

    # 前日比を出すためにカテゴリ別の件数を日次で記録する。
    # 毎時上書きするので、その日の最後の実行値が残る。
    # 1日1行しか増えないためファイルは小さいままで済む
    history = {}
    try:
        history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as e:
        print(f"[warn] {HISTORY_PATH.name} が壊れています ({e})。作り直します", file=sys.stderr)
    counts: dict[str, int] = {}
    for item in items.values():
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    history[today] = {"total": len(items), "categories": counts}
    # 保持期間を超えた分は捨てる(state と同じ基準にそろえる)
    cutoff = (today_dt - datetime.timedelta(days=retention)).isoformat()
    history = {d: v for d, v in history.items() if d >= cutoff}
    HISTORY_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8",
    )

    # ---- レポート ----
    stamp = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    print(f"=== Apple整備済製品 {stamp} JST ===")
    print(f"在庫 {len(items)}件  " + " / ".join(f"{n} {c}" for n, c in per_category))
    if len(ok_slugs) < len(categories):
        print(f"[注意] {len(categories) - len(ok_slugs)}カテゴリの取得に失敗しています")

    if first_run:
        print(f"\n初回実行のためベースラインを記録しました({len(items)}件)。")
        print("次回以降の実行で入荷・値下げ・売り切れを検知します。")
        return 0

    def show(label: str, rows: list[dict]) -> None:
        if not rows:
            return
        print(f"\n{label} {len(rows)}件")
        for it in sorted(rows, key=lambda x: -x.get("price", 0)):
            print(f"  [{it.get('category_name') or it.get('category')}] ¥{it['price']:,}  {it['title']}")
            if it.get("url"):
                print(f"      {it['url']}")

    show("🆕 新規入荷", new_arrivals)
    show("🔁 再入荷", restocked)

    if price_drops:
        print(f"\n💰 値下げ {len(price_drops)}件")
        for it, old in sorted(price_drops, key=lambda x: (x[1] - x[0]["price"]) / x[1], reverse=True):
            rate = (old - it["price"]) / old * 100
            print(f"  [{it['category_name']}] ¥{old:,} → ¥{it['price']:,} (-{rate:.1f}%)  {it['title']}")
            print(f"      {it['url']}")
    if price_rises:
        print(f"\n📈 値上げ {len(price_rises)}件")
        for it, old in price_rises:
            print(f"  [{it['category_name']}] ¥{old:,} → ¥{it['price']:,}  {it['title']}")
    if sold_out:
        print(f"\n❌ 売り切れ {len(sold_out)}件")
        for e in sold_out:
            print(f"  [{e.get('category')}] ¥{e.get('price', 0):,}  {e.get('title')}")

    if not any([new_arrivals, restocked, price_drops, price_rises, sold_out]):
        print("\n変化はありませんでした。")
    if dropped:
        print(f"\n({dropped}件を保持期間{retention}日超過で削除)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
