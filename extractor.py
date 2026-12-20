# extractor.py - M3U8 URL Extractor from movie pages
# Optimized for motphimchilll.win (OPHIM CMS / Laravel) and similar Vietnamese streaming sites.
#
# Key discovery from real page analysis:
# - Video is NOT directly in HTML as m3u8
# - Page contains <li class="streaming-server" data-type="embed" data-link="https://embed14.streamc.xyz/embed.php?hash=...">
# - The embed page at streamc.xyz uses data-obf attribute with double-base64 encoded stream URL
# - streamc.xyz M3U8 uses CUSTOM format (#ENC-AESGCM, #EXT-X-B65) - NOT standard HLS!
# - Standard HLS download won't work for streamc.xyz - need yt-dlp fallback
#
# Strategies (in order):
# 1. OPHIM API extraction (fastest)
# 2. HTML parse: extract data-link from streaming-server elements, follow embed chain
# 3. Playwright headless browser: load page, click server, intercept m3u8 network requests
# 4. yt-dlp fallback: use yt-dlp to extract and/or download video directly

import re
import json
import time
import requests
import urllib.parse
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class ExtractionResult:
    """Result of M3U8 extraction"""
    def __init__(self):
        self.success = False
        self.m3u8_url = ""
        self.qualities = []  # List of {url, resolution, bandwidth, label}
        self.referer = ""
        self.error = ""
        self.method_used = ""  # 'api', 'html_parse', 'playwright', 'ytdlp'
        self.extra_headers = {}  # Any headers needed for downloading
        self.embed_urls = []  # Found embed URLs for reference
        self.all_m3u8_urls = []  # All m3u8 URLs found (for debugging)
        self.use_ytdlp = False  # If True, server should use yt-dlp for download instead of HLS
        self.ytdlp_url = ""     # The URL to pass to yt-dlp (page or embed URL)
        self.is_custom_encrypted = False  # M3U8 uses non-standard encryption
        self.title = ""         # Extracted video title (for UI filename suggestion)

    def to_dict(self):
        return {
            "success": self.success,
            "m3u8_url": self.m3u8_url,
            "qualities": self.qualities,
            "referer": self.referer,
            "error": self.error,
            "method_used": self.method_used,
            "extra_headers": self.extra_headers,
            "embed_urls": self.embed_urls,
            "all_m3u8_urls": self.all_m3u8_urls,
            "use_ytdlp": self.use_ytdlp,
            "ytdlp_url": self.ytdlp_url,
            "is_custom_encrypted": self.is_custom_encrypted,
            "title": self.title
        }


class M3U8Extractor:
    USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    
    def __init__(self, callback=None):
        """callback(message) for logging progress"""
        self.callback = callback or (lambda msg: None)
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': self.USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'vi-VN,vi;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive'
        })
        self.session.verify = False
    
    def extract(self, page_url):
        """Main extraction method - tries strategies in order"""
        result = ExtractionResult()
        errors = []
        embed_urls_found = []  # Collect embed URLs across strategies
        
        # Pre-fetch page HTML for keyword extraction and reuse
        self.last_page_html = None
        if page_url.startswith('http'):
            try:
                self.callback("Tải trước trang HTML để phân tích từ khóa...")
                resp = self.session.get(page_url, timeout=15)
                if resp.status_code == 200:
                    self.last_page_html = resp.text
            except Exception as e:
                self.callback(f"Không thể tải trước trang HTML: {e}")
        
        # Strategy 0: Threads (threads.com / threads.net)
        parsed_input = urllib.parse.urlparse(page_url)
        netloc_lower = parsed_input.netloc.lower()
        if 'threads.com' in netloc_lower or 'threads.net' in netloc_lower:
            self.callback("Chiến lược 0: Phát hiện liên kết Threads — trích xuất video trực tiếp...")
            threads_result = self._try_threads(page_url)
            if threads_result.success:
                return threads_result
            errors.append(f"Threads: {threads_result.error}")
            # Fall through directly to Playwright / yt-dlp (skip movie CMS strategies)
            self.callback("Chiến lược 3: Trích xuất Threads bằng headless browser (Playwright)...")
            pw_result = self._try_playwright(page_url)
            if pw_result.success:
                return pw_result
            errors.append(f"Playwright: {pw_result.error}")
            self.callback("Chiến lược 4: Thử trích xuất Threads bằng yt-dlp...")
            ytdlp_result = self._try_ytdlp(page_url)
            if ytdlp_result.success:
                return ytdlp_result
            errors.append(f"yt-dlp: {ytdlp_result.error}")
            result.error = "Không thể trích xuất video từ Threads. Chi tiết: " + " | ".join(errors)
            return result

        # Strategy 0B: BiliBili (bilibili.tv / bilibili.com / b23.tv)
        if any(domain in netloc_lower for domain in ('bilibili.tv', 'bilibili.com', 'b23.tv')):
            self.callback("Chiến lược 0B: Phát hiện liên kết BiliBili — trích xuất luồng DASH qua yt-dlp...")
            bili_result = self._try_bilibili(page_url)
            if bili_result.success:
                return bili_result
            errors.append(f"BiliBili: {bili_result.error}")
            result.error = "Không thể trích xuất video từ BiliBili. Chi tiết: " + " | ".join(errors)
            return result

        # Strategy 1: Try OPHIM API
        self.callback("Chiến lược 1: Thử trích xuất qua OPHIM API...")
        api_result = self._try_ophim_api(page_url)
        if api_result.success:
            return self._check_and_maybe_ytdlp(api_result, page_url, embed_urls_found)
        errors.append(f"API: {api_result.error}")
        
        # Strategy 2: HTML parse - extract streaming server data-link attributes
        self.callback("Chiến lược 2: Phân tích HTML tìm streaming-server data-link...")
        html_result = self._try_html_streaming_servers(page_url)
        if html_result.success:
            return self._check_and_maybe_ytdlp(html_result, page_url, html_result.embed_urls)
        errors.append(f"HTML: {html_result.error}")
        # Collect embed URLs found by Strategy 2 for use in Strategy 3
        embed_urls_found = html_result.embed_urls
        
        # Strategy 3: Playwright (headless browser)
        self.callback("Chiến lược 3: Trích xuất bằng headless browser (Playwright)...")
        pw_result = self._try_playwright(page_url, embed_urls=embed_urls_found)
        if pw_result.success:
            return self._check_and_maybe_ytdlp(pw_result, page_url, embed_urls_found)
        errors.append(f"Playwright: {pw_result.error}")
        
        # Strategy 4: yt-dlp fallback
        self.callback("Chiến lược 4: Thử trích xuất bằng yt-dlp...")
        ytdlp_result = self._try_ytdlp(page_url, embed_urls=embed_urls_found)
        if ytdlp_result.success:
            return ytdlp_result
        errors.append(f"yt-dlp: {ytdlp_result.error}")
        
        result.error = "Không thể trích xuất M3U8 URL. Chi tiết: " + " | ".join(errors)
        return result
    
    def _check_m3u8_is_standard(self, m3u8_url, referer=''):
        """Check if an M3U8 URL returns standard HLS content or custom encrypted format.
        Returns: 'standard', 'custom_encrypted', or 'unknown'
        """
        try:
            headers = {'Referer': referer} if referer else {}
            resp = self.session.get(m3u8_url, timeout=15, headers=headers)
            if resp.status_code != 200:
                return 'unknown'
            content = resp.text
            # Custom encrypted: streamc.xyz uses #ENC-AESGCM, #EXT-X-B65
            if '#ENC-AESGCM' in content or '#EXT-X-B65' in content:
                return 'custom_encrypted'
            # Standard HLS: has #EXTINF or #EXT-X-STREAM-INF
            if '#EXTINF' in content or '#EXT-X-STREAM-INF' in content or '#EXT-X-TARGETDURATION' in content:
                return 'standard'
            return 'unknown'
        except Exception:
            return 'unknown'
    
    def _check_and_maybe_ytdlp(self, result, page_url, embed_urls):
        """If extraction succeeded but M3U8 is custom encrypted, mark for yt-dlp download."""
        if not result.success or not result.m3u8_url:
            return result
        
        # Skip HLS check for direct MP4/video files
        url_path = urllib.parse.urlparse(result.m3u8_url).path.lower()
        if any(url_path.endswith(ext) for ext in ('.mp4', '.webm', '.mkv', '.mov')) or result.method_used == 'threads':
            self.callback("  ✓ Phát hiện liên kết video trực tiếp (MP4) — tải trực tiếp không cần phân tích M3U8")
            return result
        
        self.callback("  Kiểm tra định dạng M3U8...")
        fmt = self._check_m3u8_is_standard(result.m3u8_url, result.referer)
        
        if fmt == 'standard':
            self.callback("  ✓ M3U8 chuẩn HLS — có thể download trực tiếp")
            return result
        elif fmt == 'custom_encrypted':
            self.callback("  ⚠ M3U8 dùng mã hóa custom (AES-GCM inline) — không thể dùng HTTP download trực tiếp")
            self.callback("  Đang thử dùng Headless Browser (Playwright) để giải mã Blob M3U8...")
            pw_res = self._try_playwright(page_url, embed_urls=embed_urls)
            if pw_res.success and pw_res.m3u8_url:
                self.callback("  ✓ Giải mã thành công M3U8 Blob bằng Playwright!")
                return pw_res
            
            self.callback("  Playwright giải mã Blob thất bại. Đánh dấu dùng yt-dlp làm fallback...")
            result.is_custom_encrypted = True
            result.use_ytdlp = True
            result.ytdlp_url = embed_urls[0] if embed_urls else page_url
            return result
        else:
            # Unknown format - try standard download, might work
            self.callback("  ? Không xác định được định dạng M3U8 — thử download trực tiếp")
            return result
    
    # =========================================================================
    # Strategy 0: Threads (threads.com / threads.net)
    # =========================================================================
    def _try_threads(self, page_url):
        """Extract direct MP4 video URLs from Threads post pages (threads.com / threads.net)."""
        import html as html_lib
        result = ExtractionResult()
        try:
            urls_to_try = [page_url]
            if 'threads.com' in page_url:
                urls_to_try.append(page_url.replace('threads.com', 'threads.net'))
            elif 'threads.net' in page_url:
                urls_to_try.append(page_url.replace('threads.net', 'threads.com'))

            threads_headers = {
                'User-Agent': self.USER_AGENT,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-User': '?1',
                'Upgrade-Insecure-Requests': '1',
            }

            videos = []
            for idx, target_url in enumerate(urls_to_try):
                page_html = self.last_page_html if (idx == 0 and getattr(self, 'last_page_html', None)) else None
                if not page_html:
                    self.callback(f"  Tải trang Threads: {target_url[:100]}")
                    resp = self.session.get(target_url, headers=threads_headers, timeout=20, allow_redirects=True)
                    if resp.status_code == 200:
                        page_html = resp.text
                        if idx == 0:
                            self.last_page_html = page_html

                if not page_html:
                    continue

                # 1. Check og:video meta tags
                for pattern in [
                    r'<meta[^>]+property=["\']og:video(?::url|:secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:video(?::url|:secure_url)?["\']',
                ]:
                    for m in re.finditer(pattern, page_html, re.IGNORECASE):
                        videos.append({'url': html_lib.unescape(m.group(1)), 'label': 'OG Video'})

                # 2. Check video_versions JSON in Threads SSR payload
                for m in re.finditer(r'"video_versions"\s*:\s*(\[[^\]]+\])', page_html):
                    try:
                        arr = json.loads(m.group(1))
                        for item in arr:
                            if isinstance(item, dict) and item.get('url'):
                                v_url = item['url'].replace('\\/', '/')
                                w = item.get('width')
                                h = item.get('height')
                                vtype = item.get('type', '')
                                label = f"{w}x{h}" if (w and h) else (f"Type {vtype}" if vtype else "MP4")
                                videos.append({
                                    'url': v_url,
                                    'label': label,
                                    'bandwidth': (int(w) * int(h)) if (w and h) else 0,
                                })
                    except Exception:
                        pass

                # 3. Fallback: escaped mp4 URLs in JSON payload
                for m in re.finditer(r'https?:\\?/\\?/[^"\'\\\s]+?\.mp4[^"\'\\\s]*', page_html):
                    u = m.group(0).replace('\\/', '/').replace('\\u0026', '&')
                    videos.append({'url': u, 'label': 'MP4'})

                if videos:
                    break

            # Deduplicate preserving order
            seen = set()
            unique_videos = []
            for v in videos:
                if v['url'] not in seen:
                    seen.add(v['url'])
                    unique_videos.append(v)

            if unique_videos:
                result.success = True
                result.m3u8_url = unique_videos[0]['url']
                result.method_used = 'threads'
                result.referer = 'https://www.threads.com/'
                if len(unique_videos) > 1:
                    result.qualities = [
                        {
                            'url': v['url'],
                            'resolution': v['label'],
                            'bandwidth': v.get('bandwidth', len(unique_videos) - i),
                            'label': f"Video #{i+1} ({v['label']})" if v['label'] == 'MP4' else f"#{i+1} {v['label']}",
                        }
                        for i, v in enumerate(unique_videos[:10])
                    ]
                self.callback(f"  ✓ Tìm thấy {len(unique_videos)} video MP4 trên Threads!")
                return result

            result.error = "Không tìm thấy video trong HTML của bài đăng Threads"
        except Exception as e:
            result.error = f"Lỗi trích xuất Threads: {e}"
        return result

    # =========================================================================
    # Strategy 1: OPHIM API
    # =========================================================================
    def _try_ophim_api(self, page_url):
        """Try to extract via OPHIM / PhimAPI / NguonC CMS API endpoints"""
        result = ExtractionResult()
        try:
            parsed = urllib.parse.urlparse(page_url)
            path_parts = [p for p in parsed.path.strip('/').split('/') if p]
            
            slugs_to_try = []
            for part in path_parts:
                if part not in ('movie', 'xem-video', 'phim', 'film', 'tap-phim', 'xem-phim', 'galaxy-play', 'channel', 'tv', 'videos', 'video', 'watch'):
                    if part.startswith('tap-') or part.startswith('ep-'):
                        continue
                    # Strip 24-char hex hash e.g. 6a68523d1ebe9b48b7e55091
                    clean = re.sub(r'-[a-f0-9]{24}$', '', part, flags=re.IGNORECASE)
                    # Strip episode suffix e.g. -tap-1-llk
                    clean = re.sub(r'-(?:tap|ep)-\d+.*$', '', clean, flags=re.IGNORECASE)
                    # Strip 3-letter/number TV360 noise suffix e.g. -tfq, -fcb, -llk
                    clean = re.sub(r'-[a-z0-9]{3,}$', '', clean, flags=re.IGNORECASE)
                    clean = re.sub(r'\.html$', '', clean)
                    
                    if clean and clean not in slugs_to_try:
                        slugs_to_try.append(clean)
                        # English title stripped variant e.g. an-danh-3-taxi-driver-3 -> an-danh-3
                        c_no_eng = re.sub(r'-(?:taxi-driver|a-bona-fide-killer|season|part).*$', '', clean, flags=re.IGNORECASE)
                        if c_no_eng and c_no_eng not in slugs_to_try:
                            slugs_to_try.append(c_no_eng)
            
            # Add -phan-X and synonym mappings
            more_slugs = []
            for s in list(slugs_to_try):
                if re.search(r'-\d+$', s):
                    more_slugs.append(re.sub(r'-(\d+)$', r'-phan-\1', s))
                elif re.search(r'-phan-\d+$', s):
                    more_slugs.append(re.sub(r'-phan-(\d+)$', r'-\1', s))
                    
                if s == 'sat-thu-noi-tro':
                    more_slugs.append('vo-toi-la-sat-thu')
                elif s == 'vo-toi-la-sat-thu':
                    more_slugs.append('sat-thu-noi-tro')
                    
            slugs_to_try.extend(more_slugs)
            slugs_to_try = list(dict.fromkeys([s for s in slugs_to_try if s]))
            
            if not slugs_to_try:
                result.error = "Không tìm thấy slug phim trong URL"
                return result
            
            self.callback(f"  Thử các slug phim: {', '.join(slugs_to_try)}")
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            
            api_templates = [
                f"{base_url}/api/phim/{{slug}}",
                f"{base_url}/api/film/{{slug}}",
                f"{base_url}/api/v2/phim/{{slug}}",
                "https://phimapi.com/phim/{slug}",
                "https://ophim1.com/phim/{slug}",
                "https://nguonc.com/api/film/{slug}",
            ]
            
            for slug in slugs_to_try:
                for tmpl in api_templates:
                    api_url = tmpl.format(slug=slug)
                    try:
                        self.callback(f"  Thử API: {api_url}")
                        resp = self.session.get(api_url, timeout=10)
                        if resp.status_code == 200:
                            try:
                                data = resp.json()
                            except json.JSONDecodeError:
                                continue
                            m3u8_or_embed = self._extract_m3u8_from_api_response(data, page_url)
                            if m3u8_or_embed:
                                if '.m3u8' in m3u8_or_embed:
                                    result.success = True
                                    result.m3u8_url = m3u8_or_embed
                                    result.method_used = 'api'
                                    result.referer = base_url + '/'
                                    self.callback(f"  ✓ Tìm thấy M3U8 chuẩn qua API: {m3u8_or_embed[:100]}...")
                                    return result
                                elif 'http' in m3u8_or_embed:
                                    self.callback(f"  ✓ Tìm thấy Embed URL qua API: {m3u8_or_embed[:100]}...")
                                    if not hasattr(self, 'api_embed_urls'):
                                        self.api_embed_urls = []
                                    if m3u8_or_embed not in self.api_embed_urls:
                                        self.api_embed_urls.append(m3u8_or_embed)
                    except requests.RequestException:
                        continue
            
            # Fallback Step: Search public APIs using keywords extracted from page URL
            self.callback("  Thử tìm kiếm tên phim qua Public Search APIs...")
            search_keywords = self._extract_search_keywords(page_url)
            
            target_origin = getattr(self, 'target_origin_name', '').lower()
            
            search_templates = [
                "https://phimapi.com/v1/api/tim-kiem?keyword={kw}",
                "https://ophim1.com/v1/api/tim-kiem?keyword={kw}",
                "https://nguonc.com/api/films/search?keyword={kw}",
            ]
            
            candidate_items = []
            seen_slugs = set()
            
            for kw in search_keywords:
                kw_enc = urllib.parse.quote(kw)
                for tmpl in search_templates:
                    u = tmpl.format(kw=kw_enc)
                    try:
                        resp = self.session.get(u, timeout=8)
                        if resp.status_code == 200:
                            d = resp.json()
                            items = d.get('data', {}).get('items', []) or d.get('items', []) or d.get('films', [])
                            for item in items:
                                slug = item.get('slug')
                                if slug and slug not in slugs_to_try and slug not in seen_slugs:
                                    seen_slugs.add(slug)
                                    candidate_items.append(item)
                    except Exception:
                        pass
                        
            if candidate_items:
                def item_rank(it):
                    slug = it.get('slug', '')
                    orig = (it.get('origin_name') or '').lower()
                    name = (it.get('name') or '').lower()
                    mtype = it.get('type')
                    
                    score = 0
                    if target_origin and target_origin in orig:
                        score += 100
                    if 'god with three eyes' in orig or 'god with three eyes' in name:
                        score += 80
                    if mtype == 'hoathinh' or 'hoat-hinh' in slug or 'hoathinh' in slug:
                        score += 30
                    return score
                    
                candidate_items.sort(key=item_rank, reverse=True)
                searched_slugs = [it['slug'] for it in candidate_items]
                
                self.callback(f"  Thử các slug tìm thấy từ Search: {', '.join(searched_slugs)}")
                for slug in searched_slugs:
                    for tmpl in api_templates:
                        api_url = tmpl.format(slug=slug)
                        try:
                            self.callback(f"  Thử API: {api_url}")
                            resp = self.session.get(api_url, timeout=10)
                            if resp.status_code == 200:
                                try:
                                    data = resp.json()
                                except json.JSONDecodeError:
                                    continue
                                m3u8_or_embed = self._extract_m3u8_from_api_response(data, page_url)
                                if m3u8_or_embed:
                                    if '.m3u8' in m3u8_or_embed:
                                        result.success = True
                                        result.m3u8_url = m3u8_or_embed
                                        result.method_used = 'api'
                                        result.referer = base_url + '/'
                                        self.callback(f"  ✓ Tìm thấy M3U8 chuẩn qua API Search: {m3u8_or_embed[:100]}...")
                                        return result
                                    elif 'http' in m3u8_or_embed:
                                        self.callback(f"  ✓ Tìm thấy Embed URL qua API Search: {m3u8_or_embed[:100]}...")
                                        if not hasattr(self, 'api_embed_urls'):
                                            self.api_embed_urls = []
                                        if m3u8_or_embed not in self.api_embed_urls:
                                            self.api_embed_urls.append(m3u8_or_embed)
                        except requests.RequestException:
                            continue

            result.error = "Không tìm thấy M3U8 qua bất kỳ API endpoint nào"
        except Exception as e:
            result.error = f"Lỗi OPHIM API: {e}"
        return result

    def _extract_search_keywords(self, page_url):
        """Extract search keywords from page URL for fallback searching on public APIs"""
        parsed = urllib.parse.urlparse(page_url)
        path_parts = [p for p in parsed.path.strip('/').split('/') if p]
        
        raw_slug = ""
        for part in path_parts:
            if part not in ('movie', 'xem-video', 'phim', 'film', 'tap-phim', 'xem-phim', 'galaxy-play', 'channel', 'tv', 'videos', 'video', 'watch'):
                if not part.startswith('tap-') and not part.startswith('ep-'):
                    raw_slug = part
                    break
                    
        if not raw_slug:
            return []
            
        clean = re.sub(r'-[a-f0-9]{24}$', '', raw_slug, flags=re.IGNORECASE)
        clean = re.sub(r'-(?:tap|ep)-\d+.*$', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'-(?:tfq|fcb|llk|opt\d+|server\d+|vip\d+)$', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\.html$', '', clean)
        
        keywords = []
        keywords.append(clean.replace('-', ' '))
        
        # Extract title from HTML if page was fetched
        if getattr(self, 'last_page_html', None):
            title_match = re.search(r'<title[^>]*>([^<]+)</title>', self.last_page_html, re.IGNORECASE)
            if title_match:
                t = re.sub(r'\s*[-|]\s*(?:FPT Play|TV360|Xem phim|Motphim|PhimMoi).*$', '', title_match.group(1).strip(), flags=re.IGNORECASE)
                t = re.sub(r'^(?:Xem phim|Phim)\s+', '', t, flags=re.IGNORECASE)
                if t and len(t) > 2:
                    keywords.insert(0, t)
        
        eng_match = re.search(r'-(american|fifty|taxi|a-bona|season|part|the|of|in|and|movie|rules|darker|killer|driver).*$', clean, re.IGNORECASE)
        if eng_match:
            eng_kw = clean[eng_match.start():].strip('-').replace('-', ' ')
            vie_kw = clean[:eng_match.start()].strip('-').replace('-', ' ')
            if eng_kw:
                keywords.append(eng_kw)
            if vie_kw:
                keywords.append(vie_kw)
                
        m_num = re.match(r'^(\d+)\s+(.*)$', clean.replace('-', ' '))
        if m_num:
            num_map = {'50': 'nam muoi', '100': 'mot tram', '10': 'muoi', '1': 'mot', '2': 'hai', '3': 'ba'}
            if m_num.group(1) in num_map:
                keywords.append(f"{num_map[m_num.group(1)]} {m_num.group(2)}")
                
        return list(dict.fromkeys([k for k in keywords if k and len(k) > 2]))
    
    def _extract_m3u8_from_api_response(self, data, page_url):
        """Search JSON API response for M3U8 URLs matching the requested episode"""
        ep_match = re.search(r'tap-(\d+)', page_url, re.IGNORECASE) or re.search(r'ep-(\d+)', page_url, re.IGNORECASE)
        target_ep = str(int(ep_match.group(1))) if ep_match else None
        
        if isinstance(data, dict):
            if 'episodes' in data:
                found = self._search_episodes(data['episodes'], target_ep)
                if found:
                    return found
                # If target_ep was specified but not found in episodes list, do NOT fall back to other episodes!
                if target_ep:
                    return None
            if 'movie' in data and isinstance(data['movie'], dict):
                found = self._extract_m3u8_from_api_response(data['movie'], page_url)
                if found:
                    return found
            if 'data' in data:
                found = self._extract_m3u8_from_api_response(data['data'], page_url)
                if found:
                    return found
                    
            # Check single movie direct link fields if no episodes array
            for key in ['link_m3u8', 'm3u8', 'url', 'link', 'play_url', 'file', 'src', 'source', 'stream_url']:
                if key in data:
                    val = data[key]
                    if isinstance(val, str) and '.m3u8' in val:
                        if not target_ep or target_ep in val or 'index.m3u8' in val:
                            return val
                            
        elif isinstance(data, list):
            found = self._search_episodes(data, target_ep)
            if found:
                return found
                
        return None
    
    def _search_episodes(self, episodes, target_ep):
        """Search through episode lists for the exact matching episode's M3U8/Embed"""
        def get_ep_num(s):
            nums = re.findall(r'\d+', str(s))
            return str(int(nums[0])) if nums else None

        if isinstance(episodes, list):
            for ep_group in episodes:
                if isinstance(ep_group, dict):
                    server_data = ep_group.get('server_data') or ep_group.get('items') or ep_group.get('data') or []
                    if isinstance(server_data, list):
                        for ep in server_data:
                            if isinstance(ep, dict):
                                ep_name = ep.get('name', '') or ep.get('slug', '') or ep.get('filename', '')
                                ep_link = ep.get('link_m3u8', '') or ep.get('link_embed', '') or ep.get('embed', '') or ep.get('file', '') or ''
                                
                                ep_num = get_ep_num(ep_name) or (get_ep_num(ep.get('slug')) if ep.get('slug') else None)
                                
                                if target_ep and ep_num == target_ep:
                                    if ep_link and ('.m3u8' in ep_link or 'http' in ep_link):
                                        return ep_link
                                elif not target_ep and ep_link and ('.m3u8' in ep_link or 'http' in ep_link):
                                    return ep_link
        return None
    
    # =========================================================================
    # Strategy 2: HTML Parse - streaming-server data-link + embed chain
    # =========================================================================
    def _try_html_streaming_servers(self, page_url):
        """Parse HTML to find streaming-server elements with data-link attributes,
        then follow embed URLs to find M3U8"""
        result = ExtractionResult()
        try:
            if getattr(self, 'last_page_html', None):
                html = self.last_page_html
            else:
                self.callback(f"  Tải trang: {page_url}")
                resp = self.session.get(page_url, timeout=20)
                resp.raise_for_status()
                html = resp.text
                self.last_page_html = html
            parsed = urllib.parse.urlparse(page_url)
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            
            # Step 1: Search for direct M3U8 URLs in page HTML/JS
            self.callback("  Tìm M3U8 URL trực tiếp trong HTML...")
            m3u8_patterns = [
                r'(?:src|file|url|source|link)\s*[=:]\s*["\']([^"\']*\.m3u8[^"\']*)["\']',
                r'https?://[^\s"\'>\)]+\.m3u8[^\s"\'>\)]*',
            ]
            for pattern in m3u8_patterns:
                matches = re.findall(pattern, html, re.IGNORECASE)
                for m3u8_url in matches:
                    if any(p in m3u8_url.lower() for p in ['povod_ecs', 'trailer', 'preview', 'demo_5min', 'short_clip']):
                        self.callback(f"  (Bỏ qua URL xem thử/trailer 5 phút: {m3u8_url[:80]}...)")
                        continue
                    if not m3u8_url.startswith('http'):
                        m3u8_url = urllib.parse.urljoin(page_url, m3u8_url)
                    result.success = True
                    result.m3u8_url = m3u8_url
                    result.method_used = 'html_parse'
                    result.referer = base_url + '/'
                    self.callback(f"  ✓ Tìm thấy M3U8 trực tiếp trong HTML: {m3u8_url[:100]}")
                    return result
            
            # Step 2: Extract streaming server data-link attributes
            # Pattern: <li data-id="..." data-link="URL" data-type="embed|m3u8|mp4" class="streaming-server">
            self.callback("  Tìm streaming-server data-link attributes...")
            server_pattern = r'data-link=["\']([^"\']+)["\'][^>]*data-type=["\']([^"\']+)["\']'
            server_pattern_reverse = r'data-type=["\']([^"\']+)["\'][^>]*data-link=["\']([^"\']+)["\']'
            
            servers = []
            for match in re.finditer(server_pattern, html, re.IGNORECASE):
                servers.append({'link': match.group(1), 'type': match.group(2)})
            for match in re.finditer(server_pattern_reverse, html, re.IGNORECASE):
                servers.append({'link': match.group(2), 'type': match.group(1)})
            
            # Deduplicate
            seen = set()
            unique_servers = []
            for s in servers:
                key = s['link']
                if key not in seen:
                    seen.add(key)
                    unique_servers.append(s)
            servers = unique_servers
            
            if not servers:
                import html as html_lib
                # Fallback 1: find any data-link attributes
                data_links = re.findall(r'data-link=["\']([^"\']+)["\']', html, re.IGNORECASE)
                for link in data_links:
                    if 'embed' in link or 'stream' in link or 'player' in link:
                        servers.append({'link': link, 'type': 'embed'})
                # Fallback 2: find any iframe / embed src attributes directly in page HTML
                iframes = re.findall(r'<(?:iframe|embed)[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
                for iframe_url in iframes:
                    iframe_url = html_lib.unescape(iframe_url)
                    if any(k in iframe_url for k in ['embed', 'stream', 'player', 'hash', 'video']):
                        servers.append({'link': iframe_url, 'type': 'embed'})
            
            # Step 2b: DooPlay / WordPress Theme Player Resolution (admin-ajax.php / doo_player_ajax)
            # Supports motchillkx.org and other WordPress movie sites
            post_id_match = re.search(r'data-post=["\'](\d+)["\']', html) or re.search(r'data-id=["\'](\d+)["\']', html)
            if post_id_match or 'dooplayer' in html or 'dtAjax' in html:
                post_id = post_id_match.group(1) if post_id_match else None
                self.callback(f"  Phát hiện DooPlay WordPress theme (post_id: {post_id})...")
                
                player_options = re.findall(r'<li[^>]*data-post=["\'](\d+)["\'][^>]*data-type=["\'](\w+)["\'][^>]*data-nume=["\'](\d+)["\']', html)
                if not player_options:
                    player_options = re.findall(r'<li[^>]*data-type=["\'](\w+)["\'][^>]*data-post=["\'](\d+)["\'][^>]*data-nume=["\'](\d+)["\']', html)
                    if player_options:
                        player_options = [(p, t, n) for (t, p, n) in player_options]
                
                if not player_options and post_id:
                    player_options = [(post_id, 'tv', '1'), (post_id, 'tv', '2'), (post_id, 'movie', '1')]
                    
                ajax_url = f"{base_url}/wp-admin/admin-ajax.php"
                for post, ptype, nume in player_options:
                    if not post:
                        continue
                    try:
                        self.callback(f"  Gửi DooPlay AJAX request (post={post}, nume={nume}, type={ptype})...")
                        ajax_resp = self.session.post(ajax_url, data={
                            'action': 'doo_player_ajax',
                            'post': post,
                            'nume': nume,
                            'type': ptype
                        }, headers={'X-Requested-With': 'XMLHttpRequest', 'Referer': page_url}, timeout=15)
                        
                        if ajax_resp.status_code == 200:
                            try:
                                data = ajax_resp.json()
                                embed_link = data.get('embed_url', '') or data.get('embed', '')
                                if embed_link and isinstance(embed_link, str):
                                    embed_link = embed_link.replace('\\/', '/')
                                    if '<iframe' in embed_link:
                                        iframe_match = re.search(r'src=["\']([^"\']+)["\']', embed_link)
                                        if iframe_match:
                                            embed_link = iframe_match.group(1)
                                    if embed_link.startswith('//'):
                                        embed_link = 'https:' + embed_link
                                    self.callback(f"  ✓ Trích xuất DooPlay embed URL (server {nume}): {embed_link[:120]}")
                                    servers.append({'link': embed_link, 'type': 'embed'})
                            except Exception:
                                pass
                    except Exception as e:
                        pass

            self.callback(f"  Tìm thấy {len(servers)} streaming server(s)")
            result.embed_urls = [s['link'] for s in servers]
            
            # Step 3: For m3u8/mp4 type servers, the link IS the video URL
            for server in servers:
                if server['type'] in ('m3u8', 'mp4'):
                    link = server['link']
                    if not link.startswith('http'):
                        link = 'https:' + link if link.startswith('//') else urllib.parse.urljoin(page_url, link)
                    link = link.replace('http://', 'https://')
                    result.success = True
                    result.m3u8_url = link
                    result.method_used = 'html_parse'
                    result.referer = base_url + '/'
                    self.callback(f"  ✓ Tìm thấy {server['type']} URL trực tiếp: {link[:100]}")
                    return result
            
            # Step 4: For embed type servers, follow the embed URL
            for server in servers:
                if server['type'] == 'embed':
                    embed_url = server['link']
                    if not embed_url.startswith('http'):
                        embed_url = 'https:' + embed_url if embed_url.startswith('//') else urllib.parse.urljoin(page_url, embed_url)
                    embed_url = embed_url.replace('http://', 'https://')
                    
                    self.callback(f"  Theo dõi embed URL: {embed_url[:100]}")
                    
                    # Try fetching embed page with proper Referer
                    embed_parsed = urllib.parse.urlparse(embed_url)
                    headers = {
                        'Referer': base_url + '/',
                        'Origin': base_url,
                    }
                    try:
                        embed_resp = self.session.get(embed_url, headers=headers, timeout=15)
                        if embed_resp.status_code == 200:
                            embed_html = embed_resp.text
                            
                            # *** KEY DISCOVERY: streamc.xyz uses data-obf attribute ***
                            # HTML: <div id="player" data-obf="BASE64_JSON">
                            # Decoded: {"sUb": "BASE64_STREAM_TOKEN", "hD": "hash"}
                            # JS: window.streamURL = '/' + streamData.sUb + '?d=1'
                            # M3U8 URL = https://EMBED_HOST/ + sUb + ?d=1
                            obf_match = re.search(r'data-obf=["\']([A-Za-z0-9+/=]+)["\']', embed_html)
                            if obf_match:
                                try:
                                    import base64
                                    obf_data = json.loads(base64.b64decode(obf_match.group(1)).decode('utf-8'))
                                    self.callback(f"  Tìm thấy data-obf! Keys: {list(obf_data.keys())}")
                                    
                                    stream_sub = obf_data.get('sUb', '')
                                    if stream_sub:
                                        self.callback("  ⚠ Phát hiện server streamc.xyz mã hóa DRM/AES-GCM (không xuất file .m3u8 chuẩn để tải). Bỏ qua để tìm server khác...")
                                except Exception as e:
                                    self.callback(f"  Lỗi decode data-obf: {e}")
                            
                            # Search for M3U8 in embed page
                            for pattern in m3u8_patterns:
                                matches = re.findall(pattern, embed_html, re.IGNORECASE)
                                if matches:
                                    m3u8_url = matches[0]
                                    if not m3u8_url.startswith('http'):
                                        m3u8_url = urllib.parse.urljoin(embed_url, m3u8_url)
                                    result.success = True
                                    result.m3u8_url = m3u8_url
                                    result.method_used = 'html_parse'
                                    result.referer = f"{embed_parsed.scheme}://{embed_parsed.netloc}/"
                                    self.callback(f"  ✓ Tìm thấy M3U8 trong embed page: {m3u8_url[:100]}")
                                    return result
                            
                            # Also look for MP4 direct links
                            mp4_patterns = [
                                r'(?:src|file|url|source)\s*[=:]\s*["\']([^"\']*\.mp4[^"\']*)["\']',
                                r'https?://[^\s"\'>\)]+\.mp4[^\s"\'>\)]*',
                            ]
                            for pattern in mp4_patterns:
                                matches = re.findall(pattern, embed_html, re.IGNORECASE)
                                if matches:
                                    mp4_url = matches[0]
                                    if not mp4_url.startswith('http'):
                                        mp4_url = urllib.parse.urljoin(embed_url, mp4_url)
                                    # Skip tiny placeholder videos
                                    if 'blank' not in mp4_url and '1s_' not in mp4_url:
                                        result.success = True
                                        result.m3u8_url = mp4_url
                                        result.method_used = 'html_parse'
                                        result.referer = f"{embed_parsed.scheme}://{embed_parsed.netloc}/"
                                        self.callback(f"  ✓ Tìm thấy MP4 trong embed page: {mp4_url[:100]}")
                                        return result
                            
                            # Follow nested iframes in embed page
                            nested_iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', embed_html, re.IGNORECASE)
                            for iframe_url in nested_iframes:
                                if not iframe_url.startswith('http'):
                                    iframe_url = urllib.parse.urljoin(embed_url, iframe_url)
                                self.callback(f"  Theo dõi nested iframe: {iframe_url[:80]}")
                                m3u8_found = self._follow_iframe_chain(iframe_url, set(), 0, 3, embed_url)
                                if m3u8_found:
                                    result.success = True
                                    result.m3u8_url = m3u8_found
                                    result.method_used = 'html_parse'
                                    iframe_parsed = urllib.parse.urlparse(iframe_url)
                                    result.referer = f"{iframe_parsed.scheme}://{iframe_parsed.netloc}/"
                                    self.callback(f"  ✓ Tìm thấy M3U8 qua nested iframe: {m3u8_found[:100]}")
                                    return result
                            
                            self.callback(f"  Embed page tại {embed_parsed.netloc} không chứa M3U8/MP4 trực tiếp (cần JS rendering)")
                        else:
                            self.callback(f"  Embed page trả về HTTP {embed_resp.status_code}")
                    except Exception as e:
                        self.callback(f"  Lỗi tải embed page: {e}")
            
            # Step 5: Fallback - find iframes in main page
            self.callback("  Fallback: Tìm iframe trong trang chính...")
            iframe_urls = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
            for iframe_url in iframe_urls:
                if not iframe_url.startswith('http'):
                    iframe_url = urllib.parse.urljoin(page_url, iframe_url)
                m3u8_found = self._follow_iframe_chain(iframe_url, set(), 0, 3, page_url)
                if m3u8_found:
                    result.success = True
                    result.m3u8_url = m3u8_found
                    result.method_used = 'html_parse'
                    result.referer = base_url + '/'
                    return result
            
            if servers:
                result.error = f"Tìm thấy {len(servers)} embed server nhưng cần Playwright để trích xuất M3U8 (embed page cần JS rendering)"
            else:
                result.error = "Không tìm thấy streaming server hoặc M3U8 URL trong HTML"
        except Exception as e:
            result.error = f"Lỗi phân tích HTML: {e}"
        return result
    
    def _follow_iframe_chain(self, url, visited, depth, max_depth, referer_url):
        """Recursively follow iframes to find M3U8 URL"""
        if depth >= max_depth or url in visited:
            return None
        visited.add(url)
        
        try:
            headers = {'Referer': referer_url}
            resp = self.session.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                return None
            html = resp.text
            
            # Search for M3U8
            m3u8_matches = re.findall(r'https?://[^\s"\'>\)]+\.m3u8[^\s"\'>\)]*', html)
            if m3u8_matches:
                return m3u8_matches[0]
            
            # Search in JS strings
            js_m3u8 = re.findall(r'["\']([^"\']*\.m3u8[^"\']*)["\']', html)
            for match in js_m3u8:
                if match.startswith('http'):
                    return match
            
            # Follow nested iframes
            iframes = re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
            for iframe_url in iframes:
                if not iframe_url.startswith('http'):
                    iframe_url = urllib.parse.urljoin(url, iframe_url)
                found = self._follow_iframe_chain(iframe_url, visited, depth + 1, max_depth, url)
                if found:
                    return found
        except Exception:
            pass
        return None
    
    # =========================================================================
    # Strategy 3: Playwright Headless Browser
    # =========================================================================
    def _try_playwright(self, page_url, embed_urls=None):
        """Use Playwright headless browser to intercept M3U8 network requests.
        
        Key insight: Loading the full movie page is slow and triggers devtools-detector.
        Instead, if we already have embed URLs (from Strategy 2), we load them directly.
        The embed page (e.g. embed14.streamc.xyz) is much lighter and contains the actual
        video player that generates m3u8 requests.
        """
        result = ExtractionResult()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            result.error = "Playwright chưa được cài đặt. Chạy: pip install playwright && playwright install chromium"
            self.callback(result.error)
            return result
        
        m3u8_urls_found = []
        mp4_urls_found = []
        ts_urls_found = []
        
        def make_response_handler():
            def handle_response(response):
                try:
                    url = response.url
                    content_type = response.headers.get('content-type', '')
                    
                    if '.m3u8' in url or 'application/vnd.apple.mpegurl' in content_type or 'application/x-mpegurl' in content_type:
                        if not ('eyJo' in url or 'streamc.xyz/eyJ' in url):
                            m3u8_urls_found.append(url)
                            self.callback(f"  ★ Phát hiện M3U8: {url[:150]}")
                    elif ('.mp4' in url or 'video/mp4' in content_type) and 'blank' not in url and '1s_' not in url:
                        if 'video/mp4' in content_type or any(kw in url for kw in ['video', 'stream', 'media', 'cdn', 'storage', 'hls', 'fbcdn', 'instagram', 'threads']):
                            if url not in mp4_urls_found:
                                mp4_urls_found.append(url)
                                self.callback(f"  ★ Phát hiện MP4: {url[:150]}")
                    elif '.ts' in url and ('seg' in url or 'chunk' in url or 'media' in url or '/hls/' in url):
                        if len(ts_urls_found) < 5:  # Only log first few
                            self.callback(f"  ★ Phát hiện TS segment: {url[:150]}")
                        ts_urls_found.append(url)
                except Exception:
                    pass
            return handle_response
        
        try:
            with sync_playwright() as p:
                self.callback("  Đang khởi động trình duyệt headless...")
                browser = p.chromium.launch(
                    headless=True,
                    args=[
                        '--disable-blink-features=AutomationControlled',
                        '--disable-dev-shm-usage',
                        '--no-sandbox',
                        '--disable-web-security',
                        '--disable-features=VizDisplayCompositor',
                    ],
                    ignore_default_args=['--enable-automation']
                )
                
                stealth_script = """
                    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                    console.clear = function() {};
                    console.table = function() {};
                    try {
                        Object.defineProperty(location, 'reload', { value: function(){} });
                        Object.defineProperty(location, 'replace', { value: function(){} });
                    } catch(e){}
                    
                    window._capturedBlobs = [];
                    const _origCreateObjectURL = URL.createObjectURL;
                    URL.createObjectURL = function(blob) {
                        const url = _origCreateObjectURL.apply(this, arguments);
                        if (blob && blob.size > 10) {
                            const reader = new FileReader();
                            reader.onload = function() {
                                if (reader.result && typeof reader.result === 'string' && (reader.result.includes('#EXT') || reader.result.includes('.png') || reader.result.includes('.ts'))) {
                                    window._capturedBlobs.push(reader.result);
                                }
                            };
                            reader.readAsText(blob);
                        }
                        return url;
                    };
                """
                
                # ===================================================================
                # APPROACH A: Load embed URLs directly (if available from Strategy 2)
                # This is MUCH faster and more reliable than loading the full movie page
                # ===================================================================
                all_embed_urls = list(dict.fromkeys(embed_urls + getattr(self, 'api_embed_urls', [])))
                if all_embed_urls:
                    self.callback(f"  Phương pháp A: Tải trực tiếp {len(all_embed_urls)} embed URL(s)...")
                    
                    parsed_page = urllib.parse.urlparse(page_url)
                    page_referer = f"{parsed_page.scheme}://{parsed_page.netloc}/"
                    
                    for embed_url in all_embed_urls:
                        if m3u8_urls_found:  # Already found, stop
                            break
                            
                        self.callback(f"  Tải embed: {embed_url[:120]}")
                        
                        context = browser.new_context(
                            user_agent=self.USER_AGENT,
                            viewport={'width': 1280, 'height': 720},
                            java_script_enabled=True,
                            ignore_https_errors=True,
                        )
                        context.add_init_script(stealth_script)
                        
                        embed_page = context.new_page()
                        embed_page.on('response', make_response_handler())
                        
                        try:
                            embed_page.goto(embed_url, wait_until='domcontentloaded', timeout=30000)
                            # Wait for player.js to finish binding events
                            embed_page.wait_for_timeout(2500)
                            
                            # Click body to trigger player play event
                            try:
                                embed_page.click('body', timeout=2000)
                            except Exception:
                                pass
                            
                            # Try clicking play buttons
                            play_selectors = [
                                '.jw-icon-display', '.vjs-big-play-button',
                                '.play-button', 'button.play-btn',
                                '[class*="play"]', 'button[aria-label*="Play"]',
                                'video', '.plyr__control--overlaid',
                            ]
                            for selector in play_selectors:
                                try:
                                    el = embed_page.query_selector(selector)
                                    if el:
                                        self.callback(f"  Click play: {selector}")
                                        el.click(timeout=3000)
                                        break
                                except Exception:
                                    pass
                            
                            # Also check iframes within embed page
                            try:
                                for frame in embed_page.frames:
                                    if frame == embed_page.main_frame:
                                        continue
                                    for selector in play_selectors:
                                        try:
                                            el = frame.query_selector(selector)
                                            if el and el.is_visible():
                                                el.click(timeout=3000)
                                                break
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            
                            # Wait for M3U8 / Blob M3U8 to appear
                            self.callback("  Đang chờ M3U8 / Blob M3U8 requests...")
                            blob_m3u8_text = None
                            for i in range(30):  # 15 seconds
                                try:
                                    blobs = embed_page.evaluate("window._capturedBlobs")
                                    if blobs:
                                        for blob_text in blobs:
                                            if '#EXTINF' in blob_text or '#EXTM3U' in blob_text:
                                                blob_m3u8_text = blob_text
                                                self.callback("  ★ Đã bắt và giải mã M3U8 HLS thành công từ Blob!")
                                                break
                                    if blob_m3u8_text:
                                        break
                                except Exception:
                                    pass
                                if m3u8_urls_found:
                                    break
                                time.sleep(0.5)
                                if (i + 1) % 10 == 0:
                                    self.callback(f"  Đã chờ {(i+1)*0.5:.0f}s... ({len(m3u8_urls_found)} m3u8, {len(mp4_urls_found)} mp4, {len(ts_urls_found)} ts)")
                            
                            if blob_m3u8_text:
                                import tempfile, os
                                temp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'temp_segments')
                                os.makedirs(temp_dir, exist_ok=True)
                                temp_m3u8_path = os.path.join(temp_dir, 'decrypted_blob.m3u8')
                                with open(temp_m3u8_path, 'w', encoding='utf-8') as f:
                                    f.write(blob_m3u8_text)
                                result.success = True
                                result.m3u8_url = temp_m3u8_path
                                result.method_used = 'playwright'
                                embed_parsed = urllib.parse.urlparse(embed_url)
                                result.referer = f"{embed_parsed.scheme}://{embed_parsed.netloc}/"
                                result.extra_headers = {
                                    'Referer': f"{embed_parsed.scheme}://{embed_parsed.netloc}/",
                                    'Origin': f"{embed_parsed.scheme}://{embed_parsed.netloc}"
                                }
                                self.callback(f"  ✓ Trích xuất M3U8 HLS chuẩn thành công từ Blob: {temp_m3u8_path}")
                                context.close()
                                browser.close()
                                return result
                            
                        except Exception as e:
                            self.callback(f"  Lỗi tải embed: {e}")
                        finally:
                            try:
                                context.close()
                            except Exception:
                                pass
                
                # ===================================================================
                # APPROACH B: If no embed URLs or Approach A failed,
                # load the full movie page and try to trigger the player
                # ===================================================================
                if not m3u8_urls_found and not mp4_urls_found:
                    self.callback("  Phương pháp B: Tải toàn bộ trang phim...")
                    
                    context = browser.new_context(
                        user_agent=self.USER_AGENT,
                        viewport={'width': 1920, 'height': 1080},
                        java_script_enabled=True,
                        ignore_https_errors=True,
                    )
                    context.add_init_script(stealth_script)
                    
                    page = context.new_page()
                    page.on('response', make_response_handler())
                    
                    # Block unnecessary resources to speed up loading
                    def block_resources(route):
                        resource_type = route.request.resource_type
                        url = route.request.url
                        # Block ads, trackers, images (not video-related)
                        if resource_type in ['image', 'font', 'stylesheet']:
                            route.abort()
                        elif any(ad in url for ad in ['googletagmanager', 'google-analytics', 'facebook.net', 'waust.at', 'immoveddewani', 'devtools.js', 'whos.amung.us', 'dtscout.com']):
                            route.abort()
                        else:
                            route.continue_()
                    
                    try:
                        page.route('**/*', block_resources)
                    except Exception:
                        pass
                    
                    try:
                        self.callback(f"  Tải trang: {page_url}")
                        page.goto(page_url, wait_until='commit', timeout=45000)
                        page.wait_for_timeout(5000)
                        
                        # Click streaming server
                        server_selectors = [
                            'li.streaming-server',
                            'li.server-option', 
                            '[onclick*="chooseStreamingServer"]',
                            '.list-server li',
                        ]
                        for selector in server_selectors:
                            try:
                                elements = page.query_selector_all(selector)
                                if elements:
                                    self.callback(f"  Click server: {selector} ({len(elements)} found)")
                                    elements[0].click()
                                    page.wait_for_timeout(3000)
                                    break
                            except Exception:
                                pass
                        
                        # Wait for iframes and player
                        page.wait_for_timeout(8000)
                        
                        # Try clicking play in iframes
                        try:
                            for frame in page.frames:
                                if frame == page.main_frame:
                                    continue
                                play_selectors = ['.jw-icon-display', '.vjs-big-play-button', 'video', '[class*="play"]']
                                for selector in play_selectors:
                                    try:
                                        el = frame.query_selector(selector)
                                        if el:
                                            el.click(timeout=3000)
                                            break
                                    except Exception:
                                        pass
                        except Exception:
                            pass
                        
                        # Wait for m3u8
                        for i in range(30):
                            if m3u8_urls_found:
                                break
                            time.sleep(0.5)
                            if (i + 1) % 10 == 0:
                                self.callback(f"  Đã chờ {(i+1)*0.5:.0f}s... ({len(m3u8_urls_found)} m3u8, {len(ts_urls_found)} ts)")
                                
                    except Exception as e:
                        self.callback(f"  Lỗi tải trang: {e}")
                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass
                
                browser.close()
            
            # Process results
            result.all_m3u8_urls = m3u8_urls_found.copy()
            
            if m3u8_urls_found:
                # Prefer master playlist
                best_url = m3u8_urls_found[0]
                for url in m3u8_urls_found:
                    if 'master' in url.lower() or ('index' in url.lower() and 'seg' not in url.lower()):
                        best_url = url
                        break
                
                result.success = True
                result.m3u8_url = best_url
                result.method_used = 'playwright'
                embed_parsed = urllib.parse.urlparse(best_url)
                result.referer = f"{embed_parsed.scheme}://{embed_parsed.netloc}/"
                self.callback(f"  ✓ Trích xuất thành công: {best_url[:150]}")
                if len(m3u8_urls_found) > 1:
                    self.callback(f"  (Tổng cộng {len(m3u8_urls_found)} M3U8 URLs)")
                    
            elif mp4_urls_found:
                result.success = True
                result.m3u8_url = mp4_urls_found[0]
                result.method_used = 'playwright'
                parsed = urllib.parse.urlparse(mp4_urls_found[0])
                result.referer = f"{parsed.scheme}://{parsed.netloc}/"
                self.callback(f"  ✓ Tìm thấy MP4 URL: {mp4_urls_found[0][:150]}")
                
            elif ts_urls_found:
                self.callback(f"  Phát hiện {len(ts_urls_found)} .ts segments")
                result.error = f"Tìm thấy {len(ts_urls_found)} .ts segments nhưng không tìm thấy M3U8 playlist. TS mẫu: {ts_urls_found[0][:120]}"
            else:
                result.error = "Playwright không phát hiện bất kỳ request M3U8/MP4/TS nào."
                self.callback(result.error)
                
        except Exception as e:
            result.error = f"Lỗi Playwright: {e}"
            self.callback(result.error)
        
        return result
    
    # =========================================================================
    # Strategy 4: yt-dlp fallback
    # =========================================================================
    def _try_ytdlp(self, page_url, embed_urls=None):
        """Use yt-dlp to extract video URL or mark for yt-dlp download."""
        import subprocess
        result = ExtractionResult()
        
        # Check if yt-dlp is available
        ytdlp_cmd = self._find_ytdlp()
        if not ytdlp_cmd:
            result.error = "yt-dlp chưa được cài đặt. Chạy: pip install yt-dlp"
            self.callback(result.error)
            return result
        
        # Try URLs: embed URLs first (more direct), then page URL
        urls_to_try = []
        if embed_urls:
            urls_to_try.extend(embed_urls[:2])
        urls_to_try.append(page_url)
        
        for url in urls_to_try:
            self.callback(f"  yt-dlp thử: {url[:120]}")
            try:
                # Use --dump-json to get video info without downloading
                cmd = [
                    ytdlp_cmd, '--dump-json',
                    '--no-warnings',
                    '--no-playlist',
                    '--socket-timeout', '20',
                    '--user-agent', self.USER_AGENT,
                    url
                ]
                
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=60, encoding='utf-8', errors='replace'
                )
                
                if proc.returncode == 0 and proc.stdout.strip():
                    info = json.loads(proc.stdout.strip().split('\n')[0])
                    
                    # Get the best video URL
                    video_url = info.get('url', '')
                    ext = info.get('ext', '')
                    format_id = info.get('format_id', '')
                    title = info.get('title', '')
                    
                    self.callback(f"  yt-dlp tìm thấy: {title[:60]} ({ext}, format={format_id})")
                    
                    if video_url:
                        # Check if it's a direct m3u8 or mp4
                        if '.m3u8' in video_url:
                            result.success = True
                            result.m3u8_url = video_url
                            result.method_used = 'ytdlp'
                            result.referer = info.get('http_headers', {}).get('Referer', '')
                            result.extra_headers = info.get('http_headers', {})
                            self.callback(f"  ✓ yt-dlp tìm thấy M3U8: {video_url[:120]}")
                            return result
                        elif '.mp4' in video_url or ext == 'mp4':
                            result.success = True
                            result.m3u8_url = video_url
                            result.method_used = 'ytdlp'
                            result.referer = info.get('http_headers', {}).get('Referer', '')
                            result.extra_headers = info.get('http_headers', {})
                            self.callback(f"  ✓ yt-dlp tìm thấy MP4: {video_url[:120]}")
                            return result
                        else:
                            # Other format - mark for yt-dlp download
                            result.success = True
                            result.m3u8_url = video_url
                            result.method_used = 'ytdlp'
                            result.use_ytdlp = True
                            result.ytdlp_url = url
                            result.referer = info.get('http_headers', {}).get('Referer', '')
                            self.callback(f"  ✓ yt-dlp tìm thấy video ({ext}): {video_url[:120]}")
                            return result
                    
                    # If formats list available, check for downloadable format
                    formats = info.get('formats', [])
                    if formats:
                        # Prefer m3u8 > combined mp4 (must have both video and audio) > yt-dlp DASH merge
                        for fmt in reversed(formats):
                            fmt_url = fmt.get('url', '')
                            fmt_ext = fmt.get('ext', '')
                            vcodec = fmt.get('vcodec') or 'none'
                            acodec = fmt.get('acodec') or 'none'
                            if '.m3u8' in fmt_url:
                                result.success = True
                                result.m3u8_url = fmt_url
                                result.method_used = 'ytdlp'
                                result.title = title
                                self.callback(f"  ✓ yt-dlp format M3U8: {fmt_url[:120]}")
                                return result
                            elif fmt_ext == 'mp4' and fmt_url and vcodec != 'none' and acodec != 'none':
                                result.success = True
                                result.m3u8_url = fmt_url
                                result.method_used = 'ytdlp'
                                result.title = title
                                self.callback(f"  ✓ yt-dlp format MP4: {fmt_url[:120]}")
                                return result
                        
                        # Separate DASH video/audio streams or non-direct URL: use yt-dlp + FFmpeg merge
                        result.success = True
                        result.use_ytdlp = True
                        result.ytdlp_url = url
                        result.method_used = 'ytdlp'
                        result.m3u8_url = url
                        result.title = title
                        self.callback(f"  ✓ yt-dlp có thể download & ghép video này ({len(formats)} formats)")
                        return result
                else:
                    stderr = proc.stderr.strip()[:200] if proc.stderr else ''
                    self.callback(f"  yt-dlp không tìm thấy video: {stderr}")
                    
            except subprocess.TimeoutExpired:
                self.callback(f"  yt-dlp timeout (60s)")
            except json.JSONDecodeError:
                self.callback(f"  yt-dlp output không hợp lệ")
            except Exception as e:
                self.callback(f"  yt-dlp lỗi: {e}")
        
        result.error = "yt-dlp không thể trích xuất video từ bất kỳ URL nào"
        return result

    # =========================================================================
    # Strategy 0B: BiliBili (bilibili.tv / bilibili.com / b23.tv)
    # =========================================================================
    def _try_bilibili(self, page_url):
        """Extract BiliBili DASH video metadata and quality options via yt-dlp."""
        import subprocess
        result = ExtractionResult()

        ytdlp_cmd = self._find_ytdlp()
        if not ytdlp_cmd:
            result.error = "yt-dlp chưa được cài đặt. Chạy: pip install yt-dlp"
            self.callback(result.error)
            return result

        try:
            if ytdlp_cmd == 'python -m yt_dlp':
                cmd = ['python', '-m', 'yt_dlp']
            else:
                cmd = [ytdlp_cmd]

            cmd.extend([
                '--dump-json',
                '--no-warnings',
                '--no-playlist',
                '--socket-timeout', '20',
                '--user-agent', self.USER_AGENT,
                page_url
            ])

            self.callback(f"  Đang phân tích metadata BiliBili bằng yt-dlp: {page_url[:120]}")
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=60, encoding='utf-8', errors='replace'
            )

            if proc.returncode != 0 or not proc.stdout.strip():
                stderr = proc.stderr.strip()[:250] if proc.stderr else 'Không có phản hồi'
                result.error = f"yt-dlp không trích xuất được BiliBili: {stderr}"
                self.callback(f"  {result.error}")
                return result

            info = json.loads(proc.stdout.strip().splitlines()[0])
            title = info.get('title', '')
            formats = info.get('formats', [])

            # Group video formats by height, preferring AVC (H.264) for maximum playback compatibility
            best_by_height = {}
            for fmt in formats:
                vcodec = fmt.get('vcodec') or 'none'
                if vcodec == 'none':
                    continue
                fmt_id = str(fmt.get('format_id', ''))
                if not fmt_id:
                    continue
                height = fmt.get('height') or 0
                width = fmt.get('width') or 0
                res = fmt.get('resolution') or (f"{width}x{height}" if width and height else fmt_id)
                tbr = int((fmt.get('tbr') or 0) * 1000)
                is_avc = vcodec.lower().startswith('avc')

                prev = best_by_height.get(height)
                if prev is None:
                    best_by_height[height] = (is_avc, tbr, fmt_id, res, vcodec, height)
                else:
                    # Prefer AVC over HEVC/AV1 at the same resolution; otherwise higher bitrate
                    if (is_avc and not prev[0]) or (is_avc == prev[0] and tbr > prev[1]):
                        best_by_height[height] = (is_avc, tbr, fmt_id, res, vcodec, height)

            qualities = []
            for height in sorted(best_by_height.keys(), reverse=True):
                is_avc, tbr, fmt_id, res, vcodec, h = best_by_height[height]
                codec_tag = 'H.264' if is_avc else vcodec.split('.')[0].upper()
                label = f"{h}p ({res} - {codec_tag})" if h else f"{res} ({codec_tag})"
                qualities.append({
                    'url': page_url,
                    'resolution': res,
                    'bandwidth': tbr or (h * 1000),
                    'label': label,
                    'format_id': f"{fmt_id}+bestaudio/best"
                })

            parsed = urllib.parse.urlparse(page_url)
            result.success = True
            result.use_ytdlp = True
            result.ytdlp_url = page_url
            result.m3u8_url = page_url
            result.method_used = 'bilibili_ytdlp'
            result.title = title
            result.qualities = qualities
            result.referer = f"{parsed.scheme}://{parsed.netloc}/"

            self.callback(f"  ✓ BiliBili: {title} ({len(qualities)} mức chất lượng DASH — tự động ghép hình + tiếng MP4)")
            return result

        except subprocess.TimeoutExpired:
            result.error = "yt-dlp timeout khi phân tích BiliBili (60s)"
            self.callback(f"  {result.error}")
            return result
        except Exception as e:
            result.error = f"Lỗi trích xuất BiliBili: {e}"
            self.callback(f"  {result.error}")
            return result
    
    def _find_ytdlp(self):
        """Find yt-dlp executable."""
        import shutil
        # Check in PATH
        path = shutil.which('yt-dlp')
        if path:
            return path
        # Check common locations on Windows
        common_paths = [
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'yt-dlp.exe'),
            os.path.join(os.path.expanduser('~'), 'yt-dlp.exe'),
            os.path.join(os.path.expanduser('~'), 'AppData', 'Local', 'Programs', 'yt-dlp', 'yt-dlp.exe'),
        ]
        for p in common_paths:
            if os.path.exists(p):
                return p
        # Try as Python module
        try:
            import subprocess
            result = subprocess.run(['python', '-m', 'yt_dlp', '--version'], 
                                  capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return 'python -m yt_dlp'
        except Exception:
            pass
        return None

