import streamlit as st
import requests
from bs4 import BeautifulSoup
import csv
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

# ページ設定
st.set_page_config(
    page_title="カクヨム文字数集計ツール",
    page_icon="📊",
    layout="wide"
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def extract_work_id(url: str) -> str:
    """URLから作品ID（数字列）を抽出する"""
    m = re.search(r'kakuyomu\.jp/works/(\d+)', url.strip())
    if m:
        return m.group(1)
    if url.strip().isdigit():
        return url.strip()
    return ""

def sanitize_filename(name: str) -> str:
    """ファイル名に使えない文字を置換する"""
    return re.sub(r'[\\/:*?"<>|]', '_', name).strip()


# =========================
# ① エピソード＆大見出し・小見出し取得（JSON解析）
# =========================
def get_episode_list(work_url: str, work_id: str):
    session = requests.Session()
    session.headers.update(HEADERS)

    res = session.get(work_url, timeout=15)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")

    json_tag = soup.select_one("#__NEXT_DATA__")
    if not json_tag or not json_tag.string:
        raise ValueError("作品データの取得に失敗しました。URLが正しいか確認してください。")

    data = json.loads(json_tag.string)
    apollo = data["props"]["pageProps"]["__APOLLO_STATE__"]

    # 作品タイトルと作者名を抽出
    work_title = ""
    work_author = ""
    work_key = f"Work:{work_id}"
    work_data = apollo.get(work_key, {})

    if work_data:
        work_title = work_data.get("title", "")
        author_ref = work_data.get("author", {})
        if isinstance(author_ref, dict) and "__ref" in author_ref:
            author_data = apollo.get(author_ref["__ref"], {})
            work_author = author_data.get("activityName", "") or author_data.get("name", "")

    if not work_title:
        og_title = soup.select_one('meta[property="og:title"]')
        if og_title:
            work_title = og_title.get("content", "").split(" - ")[0]

    # --- 全エピソードをJSONから取得し、時系列順にソート ---
    episodes = []
    ep_map = {}

    for key, val in apollo.items():
        if key.startswith("Episode:"):
            eid = val.get("id")
            title = val.get("title", "")
            published = val.get("publishedAt", "")
            if not eid or not title:
                continue
            ep_obj = {
                "id": str(eid),
                "title": title,
                "url": f"https://kakuyomu.jp/works/{work_id}/episodes/{eid}",
                "published": published,
                "major_chapter": "",  # 大見出し
                "minor_chapter": ""   # 小見出し
            }
            episodes.append(ep_obj)
            ep_map[str(eid)] = ep_obj

    episodes.sort(key=lambda x: x["published"])
    for idx, ep in enumerate(episodes, start=1):
        ep["no"] = idx

    # --- TableOfContentsChapter を取得 ---
    toc_chapters = []
    toc_refs = work_data.get("tableOfContents", [])
    if isinstance(toc_refs, list):
        for ref in toc_refs:
            if isinstance(ref, dict) and "__ref" in ref:
                toc_key = ref["__ref"]
                if toc_key in apollo:
                    toc_chapters.append(apollo[toc_key])

    if not toc_chapters:
        for key, val in apollo.items():
            if key.startswith("TableOfContentsChapter:"):
                toc_chapters.append(val)

    # --- 大見出し(level 1)・小見出し(level 2)を階層追跡しながら割り当て ---
    current_major = ""
    current_minor = ""
    major_order = []
    minor_order = []
    assigned_count = 0

    for toc_obj in toc_chapters:
        chap_ref = toc_obj.get("chapter")
        if isinstance(chap_ref, dict) and "__ref" in chap_ref:
            chap_data = apollo.get(chap_ref["__ref"], {})
            chap_title = chap_data.get("title", "").strip()
            chap_level = chap_data.get("level", 1)  # 1: 大見出し, 2: 小見出し

            if chap_level == 1:
                current_major = chap_title
                current_minor = ""  # 新しい大見出しに入ったら小見出しはリセット
                if current_major and current_major not in major_order:
                    major_order.append(current_major)
            elif chap_level >= 2:
                current_minor = chap_title
                if current_minor:
                    pair = (current_major, current_minor)
                    if pair not in minor_order:
                        minor_order.append(pair)

        # 配下のエピソードに現在の「大見出し」「小見出し」を付与
        ep_refs = toc_obj.get("episodeUnions") or toc_obj.get("episodes") or []
        for ep_ref in ep_refs:
            if isinstance(ep_ref, dict) and "__ref" in ep_ref:
                eid = ep_ref["__ref"].split(":")[-1]
                if eid in ep_map:
                    ep_map[eid]["major_chapter"] = current_major if current_major else "本編"
                    ep_map[eid]["minor_chapter"] = current_minor
                    assigned_count += 1

    # 万が一章構造が一切取れなかった場合のフォールバック
    if assigned_count == 0:
        for ep in episodes:
            ep["major_chapter"] = "本編"
        if episodes:
            major_order = ["本編"]
    else:
        for ep in episodes:
            if not ep["major_chapter"]:
                ep["major_chapter"] = "本編"
            if ep["major_chapter"] not in major_order:
                major_order.append(ep["major_chapter"])

    return episodes, major_order, minor_order, work_title, work_author


# =========================
# ② 1話あたりの文字数取得（HTMLルビ・傍点・空白・改行を厳密除外）
# =========================
def get_text_length(ep: dict, session: requests.Session) -> int:
    try:
        res = session.get(ep["url"], timeout=10)
        soup = BeautifulSoup(res.text, "html.parser")

        body = soup.select_one(".widget-episode.js-episode-body-container")
        if not body:
            return 0

        # HTMLのルビ振り仮名(<rt>)とルビ括弧(<rp>)をタグごと削除（親文字と傍点の親文字だけ残す）
        for tag in body.find_all(["rt", "rp"]):
            tag.decompose()

        text = body.get_text()

        # 念のため生テキストとして残っているカクヨム記法（ルビ・傍点）も除去
        text = re.sub(r'｜([^《]+)《[^》]*》', r'\1', text)
        text = re.sub(r'([^｜《\s\u3000]+)《[^》]*》', r'\1', text)
        text = re.sub(r'《《([^》]*)》》', r'\1', text)

        # すべての空白文字（改行・タブ・半角スペース・全角スペース・ゼロ幅スペース等）を削除
        text = re.sub(r'[\s\u3000\u200b\ufeff]', '', text)

        return len(text)
    except Exception:
        return 0


# =========================
# ③ 大見出し・小見出し別の平均文字数計算
# =========================
def calc_major_averages(results: list, major_order: list) -> list:
    data = defaultdict(list)
    for r in results:
        data[r["major_chapter"]].append(r["length"])

    averages = []
    for major in major_order:
        lengths = data.get(major, [])
        if not lengths:
            continue
        averages.append({
            "大見出し": major,
            "平均文字数": int(sum(lengths) / len(lengths)),
            "話数": len(lengths),
            "合計文字数": sum(lengths)
        })
    return averages


def calc_minor_averages(results: list, minor_order: list) -> list:
    data = defaultdict(list)
    for r in results:
        if r["minor_chapter"]:
            data[(r["major_chapter"], r["minor_chapter"])].append(r["length"])

    averages = []
    for major, minor in minor_order:
        lengths = data.get((major, minor), [])
        if not lengths:
            continue
        averages.append({
            "大見出し": major,
            "小見出し": minor,
            "平均文字数": int(sum(lengths) / len(lengths)),
            "話数": len(lengths),
            "合計文字数": sum(lengths)
        })
    return averages


def calc_total_average(results: list) -> int:
    lengths = [r["length"] for r in results if r["length"] > 0]
    return int(sum(lengths) / len(lengths)) if lengths else 0


# =========================
# ④ CSVデータ生成（メモリ上）
# =========================
def generate_csv_bytes(results: list, major_order: list, minor_order: list) -> bytes:
    major_avgs = calc_major_averages(results, major_order)
    minor_avgs = calc_minor_averages(results, minor_order)
    total_avg = calc_total_average(results)

    output = io.StringIO()
    writer = csv.writer(output)

    # ランキング（短い順）
    writer.writerow(["No", "順位", "大見出し", "小見出し", "タイトル", "文字数", "URL"])
    for i, r in enumerate(results, start=1):
        writer.writerow([
            r.get("no", ""),
            i,
            r.get("major_chapter", ""),
            r.get("minor_chapter", ""),
            r["title"],
            r["length"],
            r["url"]
        ])

    writer.writerow([])

    # 大見出しごとの平均
    writer.writerow(["大見出しごとの平均文字数"])
    writer.writerow(["大見出し", "平均文字数", "話数", "合計文字数"])
    for item in major_avgs:
        writer.writerow([item["大見出し"], f"{item['平均文字数']}文字", f"{item['話数']}話", f"{item['合計文字数']}文字"])

    # 小見出しが存在する場合のみ小見出しごとの平均も出力
    if minor_avgs:
        writer.writerow([])
        writer.writerow(["小見出しごとの平均文字数"])
        writer.writerow(["大見出し", "小見出し", "平均文字数", "話数", "合計文字数"])
        for item in minor_avgs:
            writer.writerow([item["大見出し"], item["小見出し"], f"{item['平均文字数']}文字", f"{item['話数']}話", f"{item['合計文字数']}文字"])

    writer.writerow([])

    # 全体平均
    writer.writerow(["全体平均", f"{total_avg}文字"])

    return output.getvalue().encode("utf-8-sig")


# =========================
# ⑤ Web UI（Streamlit）
# =========================
st.title("📊 カクヨム作品 文字数集計・分析ツール")
st.markdown("カクヨムの作品トップページURLを入力すると、全話の文字数・ランキング・大見出し／小見出しごとの平均文字数を集計し、CSVでダウンロードできます。")

with st.form("url_form"):
    url_input = st.text_input(
        "作品URLを入力してください",
        placeholder="https://kakuyomu.jp/works/16817330658154833594",
        value=""
    )
    submitted = st.form_submit_button("集計を開始する", type="primary")

if submitted:
    work_id = extract_work_id(url_input)
    if not work_id:
        st.error("有効なカクヨムの作品URLを入力してください。（例: `https://kakuyomu.jp/works/16817330658154833594`）")
        st.stop()

    clean_url = f"https://kakuyomu.jp/works/{work_id}"

    try:
        with st.spinner("目次・章情報を取得中..."):
            episodes, major_order, minor_order, work_title, work_author = get_episode_list(clean_url, work_id)

        if not episodes:
            st.warning("公開されているエピソードが見つかりませんでした。")
            st.stop()

        st.subheader(f"📖 {work_title}（作者: {work_author}）")
        st.caption(f"全 {len(episodes)} 話の文字数を取得しています...")

        progress_bar = st.progress(0)
        status_text = st.empty()

        results = []
        session = requests.Session()
        session.headers.update(HEADERS)

        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = {executor.submit(get_text_length, ep, session): ep for ep in episodes}

            for i, future in enumerate(as_completed(futures), start=1):
                ep = futures[future]
                ep["length"] = future.result()
                results.append(ep)

                progress_bar.progress(i / len(episodes))
                status_text.text(f"取得中 ({i}/{len(episodes)}話): {ep['title']} ({ep['length']:,}文字)")

        status_text.empty()
        progress_bar.empty()

        results_short = sorted(results, key=lambda x: x["length"])
        results_long = sorted(results, key=lambda x: x["length"], reverse=True)
        results_seq = sorted(results, key=lambda x: x["no"])

        total_chars = sum(r["length"] for r in results)
        total_avg = calc_total_average(results)
        major_avgs = calc_major_averages(results_short, major_order)
        minor_avgs = calc_minor_averages(results_short, minor_order)

        # サマリー指標
        col1, col2, col3 = st.columns(3)
        col1.metric("総話数", f"{len(episodes):,} 話")
        col2.metric("総文字数", f"{total_chars:,} 文字")
        col3.metric("1話あたりの全体平均", f"{total_avg:,} 文字")

        st.divider()

        # CSVダウンロードボタン
        csv_bytes = generate_csv_bytes(results_short, major_order, minor_order)
        base_title = work_title or "作品"
        base_author = work_author or "作者"
        filename = sanitize_filename(f"{base_title}【{base_author}】.csv")

        st.download_button(
            label="📥 集計結果をCSVでダウンロード",
            data=csv_bytes,
            file_name=filename,
            mime="text/csv",
            type="primary"
        )

        # タブで結果を整理して表示
        tab1, tab2, tab3, tab4 = st.tabs([
            "📑 章ごとの平均文字数",
            "📈 長い順ランキング",
            "📉 短い順ランキング",
            "📋 全話一覧（連載順）"
        ])

        with tab1:
            st.markdown("#### 大見出しごとの平均文字数")
            if major_avgs:
                st.dataframe(major_avgs, use_container_width=True, hide_index=True)
            else:
                st.info("大見出し情報はありません。")

            if minor_avgs:
                st.markdown("#### 小見出しごとの平均文字数")
                st.dataframe(minor_avgs, use_container_width=True, hide_index=True)

        with tab2:
            long_table = [
                {
                    "順位": i,
                    "No": r["no"],
                    "大見出し": r["major_chapter"],
                    "小見出し": r["minor_chapter"],
                    "タイトル": r["title"],
                    "文字数": r["length"],
                    "URL": r["url"]
                }
                for i, r in enumerate(results_long, start=1)
            ]
            st.dataframe(long_table, use_container_width=True, hide_index=True)

        with tab3:
            short_table = [
                {
                    "順位": i,
                    "No": r["no"],
                    "大見出し": r["major_chapter"],
                    "小見出し": r["minor_chapter"],
                    "タイトル": r["title"],
                    "文字数": r["length"],
                    "URL": r["url"]
                }
                for i, r in enumerate(results_short, start=1)
            ]
            st.dataframe(short_table, use_container_width=True, hide_index=True)

        with tab4:
            seq_table = [
                {
                    "No": r["no"],
                    "大見出し": r["major_chapter"],
                    "小見出し": r["minor_chapter"],
                    "タイトル": r["title"],
                    "文字数": r["length"],
                    "URL": r["url"]
                }
                for r in results_seq
            ]
            st.dataframe(seq_table, use_container_width=True, hide_index=True)

    except requests.exceptions.HTTPError as e:
        st.error(f"ページの読み込みに失敗しました（ステータスコード: {e.response.status_code}）。非公開作品や削除済みのURLの可能性があります。")
    except Exception as e:
        st.error(f"エラーが発生しました: {e}")