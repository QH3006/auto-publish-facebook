import os
import re
import json
import time
import hashlib
import logging
import requests
from typing import List, Dict
from datetime import datetime, date
import config
import database
import text_utils
import ai_engine
import telegram_bot
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
def is_seller_post(text: str) -> bool:
    if not text:
        return False
    norm = text_utils.normalize_text(text).lower()
    for kw in getattr(config, 'SELLER_EXCLUDE_KEYWORDS', []):
        if kw.lower() in norm:
            return True
    if re.search(r"\b(mình|em|e|tớ|mk|shop|tiệm)\s+(xin\s+)?(phép\s+)?(ad\s+|admin\s+)?(cần\s+|muốn\s+|đăng\s+|lên\s+)?(pass|bán|thanh lý|nhượng|xả)\b", norm):
        return True
    if re.search(r"\b(xin phép|xin)\s+(ad\s+|admin\s+|mọi người\s+|mn\s+)?(được\s+)?(pass|bán|thanh lý|nhượng|xả)\b", norm):
        return True
    if re.search(r"\bpass\s+(các|mấy|vài|ít|những|toàn bộ|hết|lẻ|combo|set|đồng giá|nhanh|gấp|rẻ|bớt|thu hồi|lại mấy|lại các|lại vài|lại ít|đầu sách|cuốn này|quyển này)\b", norm):
        return True
    if re.search(r"\b(mình|em|e|tớ|mk|shop|tiệm)\s+(còn|có|đang có|lên)\s+(mấy|vài|ít|một số|các)\s+(cuốn|quyển|đầu sách|bộ|sách)\b", norm):
        return True
    if len(re.findall(r"\b\d{2,3}\s*k\b|\b\d{2,3}\.\d{3}\s*đ?\b", norm)) >= 2:
        return True
    if re.search(r"(\bgiá\s*:?\s*\d{2,3}\s*k\b|\bpass\s+\d{2,3}\s*k\b|\b\d{2,3}\s*k\s*/\s*(cuốn|quyển|bộ|c)\b)", norm) and not any(w in norm for w in ["mua giá", "tài chính", "tầm giá"]):
        return True
    if any(p in norm for p in ["pass lại cho", "mình pass lại", "em pass lại", "cần pass lại", "muốn pass lại", "pass lại giá", "pass lại rẻ", "pass lại một số", "pass lại mấy", "pass bớt", "cần pass", "muốn pass"]):
        return True
    if "pass lại" in norm and not any(b in norm for b in ["ai pass lại", "tìm pass lại", "hóng pass lại", "bác nào pass lại", "bạn nào pass lại", "ai có pass lại"]):
        return True
    if any(a in norm for a in ["bạn nào cần", "ai cần", "bác nào cần", "ai quan tâm", "bác nào quan tâm", "bạn nào quan tâm", "ai thích"]):
        return True
    if any(c in norm for c in ["nhắn mình", "ib mình", "inbox mình", "liên hệ mình", "nhắn em", "ib em", "inbox em", "liên hệ em", "nhắn tin mình"]):
        if not any(b in norm for b in ["ai có", "bạn nào có", "bác nào có", "có ai có", "ai còn", "tìm mua", "cần mua", "ai pass", "bạn nào pass", "bác nào pass", "có ai pass"]):
            return True
    return False
def purge_false_seller_leads() -> int:
    removed = 0
    for lead in database.get_leads("pending"):
        if is_seller_post(lead.get("content_snippet", "")):
            if database.delete_lead(lead["id"]):
                removed += 1
    if removed:
        logging.info(f"[DỌN KHO LEAD] Đã tự động xóa {removed} bài đăng bán bị nhận nhầm trước đó.")
    return removed
def has_buyer_intent(text: str) -> bool:
    if not text or is_seller_post(text):
        return False
    norm_text = text_utils.normalize_text(text).lower()
    for kw in config.BUYER_INTENT_KEYWORDS:
        if kw.lower() in norm_text:
            return True
    return False
def _scanned_cache_path():
    return config.STORAGE_DIR / "scanned_posts_cache.json"
def _load_scanned_cache() -> Dict[str, float]:
    path = _scanned_cache_path()
    ttl = getattr(config, "LEAD_SCAN_CACHE_TTL_HOURS", 72) * 3600
    now = time.time()
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {k: float(v) for k, v in data.items() if now - float(v) < ttl}
        except Exception:
            pass
    return {}
def _save_scanned_cache(cache: Dict[str, float]):
    try:
        with open(_scanned_cache_path(), "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass
def _make_post_cache_keys(group_url: str, post_link: str, card_text: str) -> List[str]:
    keys = []
    if post_link and post_link != group_url:
        keys.append(f"url:{post_link.split('?')[0]}")
    norm = re.sub(r"\s+", " ", (card_text or "").strip().lower())[:400]
    if norm:
        keys.append(f"txt:{hashlib.md5(norm.encode('utf-8')).hexdigest()}")
    return keys
def scan_facebook_groups(max_days: int = 7, deep_scan: bool = True) -> int:
    purge_false_seller_leads()
    scanned_cache = _load_scanned_cache()
    group_urls = config.MONITORED_GROUP_URLS
    if not group_urls:
        logging.warning("Chưa cấu hình URL nhóm Facebook trong config.MONITORED_GROUP_URLS.")
        return 0
    scroll_count = 18 if deep_scan else 6
    logging.info(f"Bắt đầu quét {len(group_urls)} nhóm Facebook (Lọc bài trong {max_days} ngày gần nhất, cuộn {scroll_count} lần)...")
    from playwright.sync_api import sync_playwright
    new_leads_count = 0
    today = date.today()
    with sync_playwright() as p:
        launch_kwargs = {
            "user_data_dir": str(config.BROWSER_PROFILE_DIR),
            "headless": True,
            "args": ["--disable-notifications", "--disable-popup-blocking"],
            "viewport": {"width": 1280, "height": 900}
        }
        if config.BROWSER_CHANNEL:
            launch_kwargs["channel"] = config.BROWSER_CHANNEL
        context = p.chromium.launch_persistent_context(**launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        for g_idx, group_url in enumerate(group_urls, 1):
            logging.info(f"[{g_idx}/{len(group_urls)}] Đang truy cập nhóm: {group_url}")
            try:
                time.sleep(2.5)
                try:
                    page.goto(group_url, wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    time.sleep(3)
                    page.goto(group_url, wait_until="domcontentloaded", timeout=45000)
                time.sleep(3)
                seen_texts = set()
                group_cards = []
                for s_i in range(scroll_count):
                    try:
                        page.evaluate("""() => {
                            let feed = document.querySelector("div[role='feed']") || document.body;
                            for (let b of feed.querySelectorAll("div[role='button']")) {
                                let tx = (b.innerText || '').trim().toLowerCase();
                                if (tx === 'xem thêm' || tx === 'see more') {
                                    try { b.click(); } catch (e) {}
                                }
                            }
                            for (let a of feed.querySelectorAll("div[role='article'] a[href='#'], div[role='article'] a[role='link']")) {
                                let tx = (a.innerText || a.getAttribute('aria-label') || '').toLowerCase();
                                if (tx && (tx.includes('giờ') || tx.includes('phút') || tx.includes('ngày') || tx.includes('tuần') || tx.includes('tháng') || tx.includes('hôm qua') || /\b(hr|hrs|min|mins|day|days|yesterday)\b/.test(tx))) {
                                    try { a.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); } catch (e) {}
                                }
                            }
                        }""")
                        time.sleep(0.5)
                    except Exception:
                        pass
                    items = page.evaluate("""(grpUrl) => {
                        const cleanFbUrl = (raw) => {
                            try {
                                let u = new URL(raw);
                                ['__tn__', 'ref', 'hoisted_section_header_type', 'notif_id', 'notif_t'].forEach(k => u.searchParams.delete(k));
                                for (let k of Array.from(u.searchParams.keys())) {
                                    if (k.startsWith('__cft__')) u.searchParams.delete(k);
                                }
                                if (u.pathname.includes('/posts/') || u.pathname.includes('/permalink/')) {
                                    return u.origin + u.pathname;
                                }
                                return u.toString();
                            } catch (e) { return raw.split('?')[0]; }
                        };
                        const findPostLink = (root) => {
                            if (!root) return '';
                            let fallbackLink = '';
                            for (let a of root.querySelectorAll('a[href]')) {
                                if (a.closest("ul, [aria-label*='Bình luận' i], [aria-label*='Comment' i]")) continue;
                                let h = a.href || '';
                                if (!h || h.endsWith('#') || h.includes('/user/') || h.includes('/profile.php')) continue;
                                if (h.includes('/posts/') || h.includes('/permalink/') || h.includes('pfbid')) {
                                    return cleanFbUrl(h);
                                }
                                if (!fallbackLink && (h.includes('multi_permalinks=') || h.includes('story_fbid='))) {
                                    fallbackLink = cleanFbUrl(h);
                                }
                            }
                            if (fallbackLink) return fallbackLink;
                            for (let a of root.querySelectorAll("a[href*='set=gm.'], a[href*='set=pcb.']")) {
                                if (a.closest("ul, [aria-label*='Bình luận' i], [aria-label*='Comment' i]")) continue;
                                let mGm = (a.href || '').match(/set=gm\\.(\\d+)/);
                                if (mGm) {
                                    let base = (grpUrl || '').replace(/\\/+$/, '');
                                    return base + '/permalink/' + mGm[1] + '/';
                                }
                                return cleanFbUrl(a.href);
                            }
                            return '';
                        };
                        let out = [];
                        let feed = document.querySelector("div[role='feed']") || document.body;
                        let els = feed.querySelectorAll("div[data-ad-preview='message'], div[data-ad-comet-preview='message'], div[dir='auto']");
                        for (let el of els) {
                            if (el.closest("ul, [aria-label*='Bình luận' i], [aria-label*='Comment' i]")) continue;
                            let t = el.innerText ? el.innerText.trim() : '';
                            if (t.length < 20) continue;
                            let art = el.closest("div[role='article'], div[aria-posinset]");
                            let postLink = findPostLink(art);
                            let p = el, dateText = '', imgs = [], level = 0;
                            while (p && p !== document.body && level < 22) {
                                if (!postLink) postLink = findPostLink(p);
                                if (!dateText) {
                                    let links = p.querySelectorAll('a span, span');
                                    for (let l of links) {
                                        let txt = l.innerText || l.getAttribute('aria-label') || '';
                                        if (txt && txt.length <= 60 && (txt.includes('tháng') || txt.includes('ngày') || txt.includes('tuần') || txt.includes('hôm qua') || txt.includes('giờ') || txt.includes('phút'))) {
                                            dateText = txt;
                                            break;
                                        }
                                    }
                                }
                                if (imgs.length === 0) {
                                    let imgEls = p.querySelectorAll('img');
                                    for (let img of imgEls) {
                                        let src = img.src || '';
                                        if (src.includes('fbcdn.net') && !src.includes('emoji') && !src.includes('rsrc.php') && img.width > 90) {
                                            imgs.push(src);
                                        }
                                    }
                                }
                                if (art && p === art) break;
                                p = p.parentElement;
                                level++;
                            }
                            out.push({ text: t, postLink: postLink, dateText: dateText, imgs: imgs });
                        }
                        return out;
                    }""", group_url)
                    for it in items:
                        t = it.get("text", "").strip()
                        if t and t not in seen_texts:
                            seen_texts.add(t)
                            group_cards.append(it)
                    try:
                        page.evaluate("window.scrollBy(0, 1400)")
                    except Exception:
                        pass
                    time.sleep(1.5)
                grouped_cards, by_link = [], {}
                for it in group_cards:
                    link = (it.get("postLink") or "").strip()
                    if link:
                        if link not in by_link:
                            by_link[link] = {"text": it["text"], "postLink": link, "dateText": it.get("dateText", ""), "imgs": list(dict.fromkeys(it.get("imgs", [])))}
                            grouped_cards.append(by_link[link])
                        else:
                            if it["text"] not in by_link[link]["text"]:
                                by_link[link]["text"] += "\n" + it["text"]
                            if not by_link[link]["dateText"] and it.get("dateText"):
                                by_link[link]["dateText"] = it["dateText"]
                            for img in it.get("imgs", []):
                                if img not in by_link[link]["imgs"]:
                                    by_link[link]["imgs"].append(img)
                    else:
                        grouped_cards.append(it)
                group_cards = grouped_cards
                logging.info(f"-> Thu thập được {len(group_cards)} bài viết trong nhóm. Đang phân tích...")
                for item in group_cards:
                    try:
                        card_text = item.get("text", "")
                        raw_date_str = item.get("dateText", "")
                        post_link = item.get("postLink", "") or group_url
                        post_imgs = item.get("imgs", [])
                        if raw_date_str:
                            post_date_str = text_utils.parse_vietnamese_date(raw_date_str)
                            try:
                                p_date = datetime.strptime(post_date_str, "%Y-%m-%d").date()
                                age_days = (today - p_date).days
                                if age_days > max_days:
                                    continue
                            except Exception:
                                pass
                        if is_seller_post(card_text):
                            continue
                        has_intent = has_buyer_intent(card_text)
                        has_img_intent = len(post_imgs) > 0 and any(kw in card_text.lower() for kw in ["ai có như hình", "ai có như ảnh", "tìm như hình", "tìm như ảnh", "cần tìm như", "ai có mấy cuốn này", "ai có mấy quyển này", "tìm những cuốn này", "ai có trong hình", "ai có trong ảnh", "ai có cuốn này", "ai có quyển này", "ai còn cuốn", "ảnh đính kèm"])
                        if not has_intent and not has_img_intent:
                            continue
                        post_keys = _make_post_cache_keys(group_url, post_link, card_text)
                        if any(k in scanned_cache for k in post_keys):
                            continue
                        now_ts = time.time()
                        for k in post_keys:
                            scanned_cache[k] = now_ts
                        if not ai_engine.verify_buyer_post_with_ai(card_text):
                            logging.info(f"   -> [BỎ QUA - AI XÁC ĐỊNH LÀ NGƯỜI BÁN]: \"{card_text[:60]}...\"")
                            continue
                        snippet = card_text.replace("\n", " ").strip()[:140]
                        logging.info(f"[PHÁT HIỆN BÀI ĐĂNG CÓ Ý ĐỊNH MUA]: \"{snippet}...\"")
                        matched_books = []
                        text_matches = database.search_available_books(card_text)
                        for b in text_matches:
                            b["matched_source"] = "Văn bản bài đăng"
                            matched_books.append(b)
                        if post_imgs:
                            temp_dir = config.STORAGE_DIR / "group_temp"
                            temp_dir.mkdir(parents=True, exist_ok=True)
                            for img_idx, img_url in enumerate(post_imgs[:2]):
                                try:
                                    resp = requests.get(img_url, timeout=12)
                                    if resp.status_code == 200:
                                        img_name = f"lead_{hashlib.md5(img_url.encode()).hexdigest()[:8]}.jpg"
                                        temp_path = str(temp_dir / img_name)
                                        with open(temp_path, "wb") as f:
                                            f.write(resp.content)
                                        logging.info(f"   [ĐỌC ẢNH ĐÍNH KÈM] Gọi Gemini Vision đọc bìa/ghi chú (ảnh {img_idx+1})...")
                                        vision_data = ai_engine.extract_buyer_inquiry_from_image(temp_path, post_text=card_text)
                                        time.sleep(2.5)
                                        if vision_data.get("is_buyer") is False:
                                            logging.info("   -> [BỎ QUA - VISION XÁC ĐỊNH ẢNH/BÀI BÁN]")
                                            matched_books.clear()
                                            break
                                        found_titles = vision_data.get("titles", [])
                                        if found_titles:
                                            logging.info(f"   -> Đọc được từ ảnh: {found_titles}")
                                            for title in found_titles:
                                                v_matches = database.search_available_books(title)
                                                for vb in v_matches:
                                                    if not any(mb["id"] == vb["id"] for mb in matched_books):
                                                        vb["matched_source"] = f"Ảnh đính kèm ('{title}')"
                                                        matched_books.append(vb)
                                except Exception as img_err:
                                    logging.debug(f"Error scanning buyer image: {img_err}")
                        if not matched_books:
                            continue
                        if len(matched_books) == 1:
                            b0 = matched_books[0]
                            combined_title = b0["title"]
                        else:
                            lines_fmt = []
                            for mb in matched_books:
                                p_txt = f" ({telegram_bot.format_price_vnd(mb.get('price'))})" if mb.get("price") else ""
                                lines_fmt.append(f"• {mb['title']}{p_txt}")
                            combined_title = "\n".join(lines_fmt)
                        saved = database.save_lead(
                            group_url=group_url,
                            post_url=post_link,
                            content_snippet=snippet,
                            matched_book_id=matched_books[0]["id"],
                            matched_book_title=combined_title
                        )
                        if saved:
                            new_leads_count += 1
                            titles_log = ", ".join(mb["title"] for mb in matched_books)
                            logging.info(f"-> [TRÙNG KHỚP KHO SÁCH! ({len(matched_books)} cuốn)] Khách hỏi: {titles_log} | Link: {post_link}")
                            telegram_bot.notify_new_lead({
                                "matched_book_title": matched_books[0]["title"],
                                "price": matched_books[0].get("price", ""),
                                "category": matched_books[0].get("category", ""),
                                "matched_source": matched_books[0].get("matched_source", ""),
                                "books": matched_books,
                                "content_snippet": snippet,
                                "post_url": post_link
                            })
                    except Exception as err:
                        logging.debug(f"Error processing item: {err}")
                        continue
            except Exception as e:
                logging.error(f"Lỗi khi quét nhóm {group_url}: {e}")
        context.close()
    _save_scanned_cache(scanned_cache)
    logging.info(f"Hoàn thành quét nhóm. Phát hiện {new_leads_count} khách hỏi mua trùng khớp kho sách.")
    return new_leads_count
if __name__ == "__main__":
    scan_facebook_groups(max_days=7, deep_scan=True)
