import requests
from bs4 import BeautifulSoup
import time
import csv
import json
import re

BASE_URL = "https://kakuyomu.jp"
WORK_URL = "https://kakuyomu.jp/works/16817330658154833594"
WORK_ID = WORK_URL.rstrip("/").split("/")[-1]

HEADERS = {
    "User-Agent": "Mozilla/5.0"
}

def get_episode_list():
    res = requests.get(WORK_URL, headers=HEADERS)
    soup = BeautifulSoup(res.text, "html.parser")

    print('DEBUG: works page title=', soup.title.string if soup.title else 'N/A')
    print('DEBUG: length res.text=', len(res.text))

    episodes = []

    # 1) try to get all episodes from __NEXT_DATA__ (Apollo cache)
    json_tag = soup.select_one('#__NEXT_DATA__')
    if json_tag and json_tag.string:
        try:
            nd = json.loads(json_tag.string)
            apollo_state = nd.get('props', {}).get('pageProps', {}).get('__APOLLO_STATE__', {})
            episode_items = []
            for key, value in apollo_state.items():
                if isinstance(key, str) and key.startswith('Episode:') and isinstance(value, dict):
                    episode_id = value.get('id')
                    title = value.get('title', '').strip()
                    published = value.get('publishedAt', '')
                    if not episode_id or not title:
                        continue
                    episode_items.append((episode_id, title, published))

            # 挿入order: 第X話順、なければ公開日順
            def sort_key(item):
                num = 999999
                m = re.search(r"第(\d+)話", item[1])
                if m:
                    try:
                        num = int(m.group(1))
                    except ValueError:
                        pass
                return (num, item[2] or '')

            episode_items.sort(key=sort_key)

            chapter_counter = {}
            for episode_id, title, published in episode_items:
                ep_match = re.search(r'第(\d+)話', title)
                episode_num = int(ep_match.group(1)) if ep_match else None
                if episode_num is not None:
                    chapter_counter[episode_num] = chapter_counter.get(episode_num, 0) + 1
                    chapter = f'第{chapter_counter[episode_num]}章'
                else:
                    chapter = ''

                episodes.append({
                    'title': title,
                    'url': f'{BASE_URL}/works/{WORK_ID}/episodes/{episode_id}',
                    'episode': ep_match.group(0) if ep_match else '',
                    'chapter': chapter,
                })

            if episodes:
                print('DEBUG: episodes from __NEXT_DATA__:', len(episodes))
                return episodes

        except Exception as e:
            print('DEBUG: failed parsing __NEXT_DATA__', e)

    # 2) fallback: parse DOM list (動的読み込みで7話のみだと不足するが残置)
    chapter_counter = {}
    for a in soup.select("a.WorkTocSection_link__ocg9K"):  # つづきを表示後のブロックにも対応
        href = a.get("href")
        title_tag = a.select_one(".WorkTocSection_title__H2007")
        title = title_tag.get_text(strip=True) if title_tag else a.get_text(strip=True)

        if href:
            m = re.search(r"第(\d+)話", title)
            if m:
                episode_number = f"第{m.group(1)}話"
                ep_num = int(m.group(1))
                chapter_counter[ep_num] = chapter_counter.get(ep_num, 0) + 1
                chapter = f"第{chapter_counter[ep_num]}章"
            else:
                episode_number = ""
                chapter = ""

            episodes.append({
                'title': title,
                'url': BASE_URL + href,
                'episode': episode_number,
                'chapter': chapter,
            })

    print('DEBUG: episodes from DOM', len(episodes))
    return episodes


def get_text_length(url):
    res = requests.get(url, headers=HEADERS)
    soup = BeautifulSoup(res.text, "html.parser")

    # 2つのクラスを同じ要素に持つ場合はピリオドで連結（スペースではない）
    body = soup.select_one(".widget-episode.js-episode-body-container")
    if not body:
        return 0

    text = body.get_text(strip=True)
    
    # ルビを除外：｜漢字《ひらがな》 形式と《ひらがな》形式を削除
    text = re.sub(r'｜[^《]*《[^》]*》', '', text)  # ｜..《..》 パターン
    text = re.sub(r'《[^》]*》', '', text)  # 《..》 パターン
    
    # 空白・改行を除外
    text = re.sub(r'[\n\r\t　 ]', '', text)  # 改行・タブ・全角空白・半角空白を削除
    
    return len(text)


def create_ranking():
    episodes = get_episode_list()
    results = []

    for i, ep in enumerate(episodes):
        try:
            length = get_text_length(ep["url"])
            chapter = ep.get("chapter", "")

            print(f"{i+1}/{len(episodes)} {chapter} {ep['title']} : {length}文字")

            # すべての話数を出力したい場合は閾値フィルタを外す（2000文字以上だけだと対象がゼロの可能性がある）
            ep["length"] = length
            ep["chapter"] = chapter
            results.append(ep)

            time.sleep(0.5)

        except Exception as e:
            print("Error:", e)

    # 文字数で昇順ソート（短い順）
    results.sort(key=lambda x: x["length"])

    return results


def save_csv(results):
    with open("kakuyomu_ranking.csv", "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["順位", "章", "話数", "タイトル", "文字数", "URL"])

        for i, r in enumerate(results, start=1):
            writer.writerow([
                i,
                r.get("chapter", ""),
                r["episode"],
                r["title"],
                r["length"],
                r["url"]
            ])


if __name__ == "__main__":
    ranking = create_ranking()

    print("\n=== 上位10件（短い順）===")
    for i, r in enumerate(ranking[:10], start=1):
        print(f"{i}位 {r.get('chapter','')} {r['episode']} {r['title']} : {r['length']}文字")

    save_csv(ranking)

    print("\nCSV出力しました → kakuyomu_ranking.csv")