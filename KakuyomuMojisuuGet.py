import requests
from bs4 import BeautifulSoup
import time
import csv
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

BASE_URL = "https://kakuyomu.jp"
WORK_URL = "https://kakuyomu.jp/works/16817330658154833594"
WORK_ID = WORK_URL.rstrip("/").split("/")[-1]

HEADERS = {
    "User-Agent": "Mozilla/5.0"
}

# =========================
# Session（高速化）
# =========================
session = requests.Session()
session.headers.update(HEADERS)


# =========================
# ① エピソード取得（章順も返す）
# =========================
def get_episode_list():
    # --- JSONから全話取得 ---
    res = session.get(WORK_URL)
    soup = BeautifulSoup(res.text, "html.parser")

    json_tag = soup.select_one("#__NEXT_DATA__")
    data = json.loads(json_tag.string)

    apollo = data["props"]["pageProps"]["__APOLLO_STATE__"]

    # 作品タイトルと作者名を抽出
    work_title = ""
    work_author = ""
    work_key = f"Work:{WORK_ID}"
    if work_key in apollo:
        work_data = apollo[work_key]
        work_title = work_data.get("title", "")
        author_ref = work_data.get("author", {})
        if isinstance(author_ref, dict) and "__ref" in author_ref:
            author_key = author_ref["__ref"]
            author_data = apollo.get(author_key, {})
            work_author = author_data.get("activityName", "") or author_data.get("name", "")
    # JSONで取得できなかった場合はCSSクラスから取得
    if not work_title or not work_author:
        links = soup.find_all(
            lambda tag: tag.name and
            "LinkAppearance_link__POVTP" in tag.get("class", []) and
            "LinkAppearance_hoverblueWithUnderline__y_22T" in tag.get("class", [])
        )
        texts = [l.get_text(strip=True) for l in links if l.get_text(strip=True)]
        if not work_title and len(texts) >= 1:
            work_title = texts[0]
        if not work_author and len(texts) >= 2:
            work_author = texts[1]

    episodes = []

    for key, val in apollo.items():
        if key.startswith("Episode:"):
            eid = val.get("id")
            title = val.get("title", "")
            published = val.get("publishedAt", "")

            if not eid or not title:
                continue

            episodes.append({
                "title": title,
                "url": f"{BASE_URL}/works/{WORK_ID}/episodes/{eid}",
                "published": published
            })

    # 時系列順
    episodes.sort(key=lambda x: x["published"])
    # 連番を付与（時系列順に1始まり）
    for idx, ep in enumerate(episodes, start=1):
        ep["no"] = idx
    print("DEBUG: episodes =", len(episodes))

    # --- Seleniumで章取得 ---
    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()))
    driver.get(WORK_URL)
    time.sleep(3)

    triggers = driver.find_elements(By.CSS_SELECTOR, '[class*="WorkTocAccordion_trigger"]')

    chapter_titles = []
    for t in triggers:
        txt = t.text.replace("\n", " ").strip()
        txt = txt.replace("\u3000", " ").strip()
        if "話" in txt:  # 章行だけ取る
            chapter_titles.append(txt)

    driver.quit()

    print("DEBUG: chapters =", chapter_titles)

    # --- 章順確定（これが超重要） ---
    chapter_order = chapter_titles.copy()

    # --- 話数で章割り当て ---
    chapter_counts = []
    for c in chapter_titles:
        m = re.search(r'(\d+)話', c)
        chapter_counts.append(int(m.group(1)) if m else 0)

    index = 0
    for chap_i, count in enumerate(chapter_counts):
        for _ in range(count):
            if index >= len(episodes):
                break
            episodes[index]["chapter"] = chapter_titles[chap_i]
            index += 1

    return episodes, chapter_order, work_title, work_author


# =========================
# ② 文字数取得
# =========================
def get_text_length(ep):
    try:
        res = session.get(ep["url"], timeout=10)
        soup = BeautifulSoup(res.text, "html.parser")

        body = soup.select_one(".widget-episode.js-episode-body-container")
        if not body:
            return 0

        text = body.get_text()

        # ルビは読みだけ外し、親文字は残す
        # 空白を挟む「日車　《ひぐるま》」のような表記はルビ扱いしない
        text = re.sub(r'｜([^《]+)《[^》]*》', r'\1', text)
        text = re.sub(r'([^｜《\s　]+)《[^》]*》', r'\1', text)

        # 傍点は装飾だけ外し、中の文字は残す
        text = re.sub(r'《《([^》]*)》》', r'\1', text)

        # 空白削除
        text = re.sub(r'[\n\r\t　 ]', '', text)

        return len(text)

    except:
        return 0


# =========================
# ③ ランキング（並列）
# =========================
def create_ranking():
    episodes, chapter_order, work_title, work_author = get_episode_list()
    results = []

    print("\n=== 文字数取得開始（並列） ===")

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {executor.submit(get_text_length, ep): ep for ep in episodes}

        for i, future in enumerate(as_completed(futures), start=1):
            ep = futures[future]
            length = future.result()

            ep["length"] = length
            results.append(ep)

            print(f"{i}/{len(episodes)} {ep.get('chapter','')} {ep['title']} : {length}文字")

    # 短い順
    results.sort(key=lambda x: x["length"])

    return results, chapter_order, work_title, work_author


# =========================
# ④ 章平均（章順保証）
# =========================
def calc_chapter_averages(results, chapter_order):
    chapter_data = defaultdict(list)

    for r in results:
        chapter = r.get("chapter", "不明")
        chapter_data[chapter].append(r["length"])

    averages = []

    for chapter in chapter_order:
        lengths = chapter_data.get(chapter, [])
        if not lengths:
            continue

        avg = int(sum(lengths) / len(lengths))
        count = len(lengths)

        averages.append((chapter, avg, count))

    return averages


# =========================
# ⑤ 全体平均
# =========================
def calc_total_average(results):
    lengths = [r["length"] for r in results if r["length"] > 0]
    return int(sum(lengths) / len(lengths))


# =========================
# ⑥ CSV出力
# =========================
def sanitize_filename(name: str) -> str:
    # Windowsで使えない文字を置換する
    # \ / : * ? " < > | を '_' に置換し、先頭・末尾の空白を除去
    return re.sub(r'[\\/:*?"<>|]', '_', name).strip()


def save_csv(results, chapter_order, work_title="", work_author=""):
    averages = calc_chapter_averages(results, chapter_order)
    total_avg = calc_total_average(results)

    base_title = work_title or "作品"
    base_author = work_author or "作者"
    filename = f"{base_title}【{base_author}】.csv"
    filename = sanitize_filename(filename)

    with open(filename, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)

        # ランキング（No 列を追加）
        writer.writerow(["No", "順位", "章", "タイトル", "文字数", "URL"])
        for i, r in enumerate(results, start=1):
            writer.writerow([
                r.get("no", ""),
                i,
                r.get("chapter", ""),
                r["title"],
                r["length"],
                r["url"]
            ])

        writer.writerow([])

        # 章平均
        writer.writerow(["章ごとの平均文字数"])
        for chapter, avg, count in averages:
            writer.writerow([chapter, f"{avg}文字", f"{count}話"])

        writer.writerow([])

        # 全体平均
        writer.writerow(["全体平均", f"{total_avg}文字"])


# =========================
# 実行
# =========================
if __name__ == "__main__":
    ranking, chapter_order, work_title, work_author = create_ranking()

    print(f"\n【作品名】{work_title}")
    print(f"【作者名】{work_author}")

    print("\n=== 上位10件（長い順）===")
    for i, r in enumerate(sorted(ranking, key=lambda x: x["length"], reverse=True)[:10], start=1):
        print(f"No.{r.get('no','')} {i}位 {r.get('chapter','')} {r['title']} : {r['length']}文字")

    print("\n=== 上位10件（短い順）===")
    for i, r in enumerate(ranking[:10], start=1):
        print(f"No.{r.get('no','')} {i}位 {r.get('chapter','')} {r['title']} : {r['length']}文字")

    print("\n=== 章ごとの平均文字数 ===")
    for c, avg, cnt in calc_chapter_averages(ranking, chapter_order):
        print(f"{c} → {avg}文字（{cnt}話）")

    total_avg = calc_total_average(ranking)
    print(f"\n全体平均 → {total_avg}文字")

    save_csv(ranking, chapter_order, work_title, work_author)

    print(f"\nCSV出力しました → {sanitize_filename(f'{work_title}【{work_author}】.csv')}")
