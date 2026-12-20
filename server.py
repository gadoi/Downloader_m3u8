import os
import sys
import json
import http.server
import socketserver
import urllib.request
import urllib.parse
import urllib.error
import concurrent.futures
import time
import shutil
import threading
import ssl
import requests
import urllib3
import uuid
import subprocess

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

try:
    import extractor
except ImportError:
    extractor = None

# Disable insecure warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Create SSL context to bypass certificate verification for sites with SSL issues
ssl_context = ssl._create_unverified_context()

PORT = 12345
SCRATCH_DIR = os.path.dirname(os.path.abspath(__file__))
TEMP_DIR = os.path.join(SCRATCH_DIR, "temp_segments")

# Global state for tracking download
download_state = {
    "status": "idle",
    "total_segments": 0,
    "completed_segments": 0,
    "speed": 0.0,
    "eta": 0.0,
    "error_message": "",
    "output_file": "",
    "log": [],
    "current_job": None,
    "queue": []
}

# Queue system
download_queue = [] # List of job dicts

state_lock = threading.Lock()
pause_lock = threading.Lock()
global_pause_until = 0.0
cancel_flag = threading.Event()
active_executor = None

queue_event = threading.Event()

def add_log(message):
    with state_lock:
        timestamp = time.strftime("[%H:%M:%S]")
        log_line = f"{timestamp} {message}"
        download_state["log"].append(log_line)
        if len(download_state["log"]) > 100:
            download_state["log"].pop(0)
        print(log_line)

def get_session(headers_dict=None, cookies_str=None, referer=None):
    session = requests.Session()
    default_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': '*/*',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive'
    }
    if referer:
        default_headers['Referer'] = referer
    
    session.headers.update(default_headers)
    
    if headers_dict:
        session.headers.update(headers_dict)
        
    if cookies_str:
        session.headers.update({'Cookie': cookies_str})
        
    return session

def parse_m3u8(playlist_url, headers=None, cookies=None, referer=None):
    if os.path.exists(playlist_url):
        with open(playlist_url, 'r', encoding='utf-8') as f:
            content = f.read()
        base_dir_url = ""
        base_domain_url = ""
    else:
        parsed_playlist = urllib.parse.urlparse(playlist_url)
        if not referer:
            referer = f"{parsed_playlist.scheme}://{parsed_playlist.netloc}/"
            
        session = get_session(headers, cookies, referer)
        
        response = session.get(playlist_url, verify=False, timeout=30)
        response.raise_for_status()
        content = response.text
        
        base_dir_url = playlist_url.rsplit('/', 1)[0] + '/'
        base_domain_url = f"{parsed_playlist.scheme}://{parsed_playlist.netloc}"
    
    lines = content.splitlines()
    
    result = {
        'type': 'media',
        'qualities': [],
        'segments': [],
        'encryption': None,
        'total_duration': 0.0
    }
    
    # Check if master playlist
    is_master = False
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF"):
            is_master = True
            break
            
    if is_master:
        result['type'] = 'master'
        current_quality = {}
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-STREAM-INF"):
                attrs = line.split(":", 1)[1]
                attr_dict = {}
                for attr in attrs.split(","):
                    if "=" in attr:
                        k, v = attr.split("=", 1)
                        attr_dict[k.strip()] = v.strip('"')
                
                res = attr_dict.get("RESOLUTION", "Unknown")
                bw = int(attr_dict.get("BANDWIDTH", 0))
                current_quality = {
                    'resolution': res,
                    'bandwidth': bw,
                    'label': res
                }
            elif not line.startswith("#"):
                # URL
                if line.startswith("http://") or line.startswith("https://"):
                    url = line
                elif line.startswith("/"):
                    url = base_domain_url + line
                else:
                    url = base_dir_url + line
                
                current_quality['url'] = url
                result['qualities'].append(current_quality)
                current_quality = {}
        
        # Sort qualities by bandwidth
        result['qualities'].sort(key=lambda x: x.get('bandwidth', 0), reverse=True)
        return result
        
    # Media playlist parsing
    for line in lines:
        line = line.strip()
        if not line:
            continue
            
        if line.startswith("#EXT-X-KEY"):
            attrs = line.split(":", 1)[1]
            attr_dict = {}
            # simple parse
            parts = attrs.split(",")
            for p in parts:
                if "=" in p:
                    k, v = p.split("=", 1)
                    attr_dict[k.strip()] = v.strip('"')
                    
            if attr_dict.get("METHOD") == "AES-128":
                key_url = attr_dict.get("URI")
                if key_url:
                    if not (key_url.startswith("http://") or key_url.startswith("https://")):
                        if key_url.startswith("/"):
                            key_url = base_domain_url + key_url
                        else:
                            key_url = base_dir_url + key_url
                            
                result['encryption'] = {
                    'method': 'AES-128',
                    'key_url': key_url,
                    'iv': attr_dict.get("IV")
                }
                
        elif line.startswith("#EXTINF"):
            try:
                duration_str = line.split(":", 1)[1].split(",")[0]
                result['total_duration'] += float(duration_str)
            except:
                pass
                
        elif not line.startswith("#"):
            if line.startswith("http://") or line.startswith("https://"):
                segment_url = line
            elif line.startswith("/"):
                segment_url = base_domain_url + line
            else:
                segment_url = base_dir_url + line
                
            result['segments'].append(segment_url)
            
    return result

def decrypt_segment(data, key, iv):
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return unpad(cipher.decrypt(data), AES.block_size)

def download_segment(args):
    global global_pause_until
    if cancel_flag.is_set():
        return None, False
        
    url, index, total_segments, session, encryption = args
    temp_path = os.path.join(TEMP_DIR, f"segment_{index:05d}.ts")
    
    if os.path.exists(temp_path) and os.path.getsize(temp_path) > 0:
        return temp_path, True
        
    max_retries = 25
    
    for attempt in range(1, max_retries + 1):
        if cancel_flag.is_set():
            return None, False
            
        while True:
            if cancel_flag.is_set():
                return None, False
            with state_lock:
                pause_time = global_pause_until
            now = time.time()
            if now < pause_time:
                time.sleep(1.0)
            else:
                break
                
        time.sleep(0.05)

        try:
            response = session.get(url, timeout=30, verify=False)
            if response.status_code == 200:
                data = response.content
                
                # Decrypt if needed
                if encryption and encryption.get('method') == 'AES-128':
                    key = encryption.get('key_bytes')
                    iv_str = encryption.get('iv')
                    if iv_str:
                        iv = bytes.fromhex(iv_str.replace('0x', ''))
                    else:
                        iv = index.to_bytes(16, byteorder='big')
                        
                    try:
                        data = decrypt_segment(data, key, iv)
                    except Exception as e:
                        add_log(f"Lỗi giải mã đoạn {index}: {e}")
                        return temp_path, False
                        
                with open(temp_path, "wb") as f:
                    f.write(data)
                return temp_path, True
            
            if response.status_code in [429, 503, 504, 528]:
                with pause_lock:
                    now = time.time()
                    pause_duration = 15
                    if global_pause_until > now - 5:
                        pause_duration = 30
                    global_pause_until = now + pause_duration
                    
                if attempt in [3, 6, 12, 18, 24] or attempt == max_retries:
                    add_log(f"Đoạn {index} gặp lỗi HTTP {response.status_code} ({response.reason}). Thử lại lần {attempt}/{max_retries} sau khi tạm dừng {pause_duration} giây...")
                
                if attempt == max_retries:
                    return temp_path, False
                time.sleep(min(45, attempt * 3))
            else:
                if attempt in [3, 6, 12, 18, 24] or attempt == max_retries:
                    add_log(f"Đoạn {index} gặp lỗi HTTP {response.status_code} ({response.reason}). Thử lại lần {attempt}/{max_retries}...")
                if attempt == max_retries:
                    return temp_path, False
                time.sleep(attempt * 2)
        except Exception as e:
            with pause_lock:
                now = time.time()
                pause_duration = 10
                if global_pause_until > now - 5:
                    pause_duration = 20
                global_pause_until = now + pause_duration
                
            if attempt in [3, 6, 12, 18, 24] or attempt == max_retries:
                add_log(f"Đoạn {index} lỗi kết nối/timeout. Thử lại lần {attempt}/{max_retries} sau khi tạm dừng {pause_duration} giây...")
            
            if attempt == max_retries:
                return temp_path, False
            time.sleep(min(30, attempt * 2))
            
    return temp_path, False

def convert_ts_to_mp4(ts_path, mp4_path):
    cmd = ['ffmpeg', '-y', '-i', ts_path, '-c', 'copy', '-bsf:a', 'aac_adtstoasc', mp4_path]
    subprocess.run(cmd, check=True, capture_output=True)

def cleanup_temp():
    if os.path.exists(TEMP_DIR):
        add_log("Đang dọn dẹp thư mục tạm...")
        try:
            shutil.rmtree(TEMP_DIR)
            add_log("Dọn dẹp hoàn tất.")
        except Exception as e:
            add_log(f"Lỗi dọn dẹp thư mục tạm: {e}")
def process_ytdlp_job(job):
    """Download video using yt-dlp subprocess (supports DASH video+audio merging via FFmpeg)."""
    ytdlp_url = job.get('ytdlp_url') or job['url']
    output_file = job['output_path']
    root, ext = os.path.splitext(output_file)
    if not ext or ext.lower() == '.ts':
        output_file = root + '.mp4'
    
    with state_lock:
        download_state["status"] = "downloading"
        download_state["total_segments"] = 100
        download_state["completed_segments"] = 0
        download_state["speed"] = 0.0
        download_state["eta"] = ""
        download_state["error_message"] = ""
        download_state["output_file"] = output_file
        download_state["log"] = []
        download_state["current_job"] = job
    
    job['status'] = 'downloading'
    add_log(f"Bắt đầu tải bằng yt-dlp: {ytdlp_url[:120]}")
    
    # Find yt-dlp
    import shutil as _shutil
    ytdlp_cmd = _shutil.which('yt-dlp')
    if not ytdlp_cmd:
        # Try python module
        try:
            test = subprocess.run(['python', '-m', 'yt_dlp', '--version'], 
                                capture_output=True, text=True, timeout=10)
            if test.returncode == 0:
                ytdlp_cmd = None  # Will use python -m yt_dlp
        except Exception:
            pass
    
    if not ytdlp_cmd:
        # Try to install
        add_log("yt-dlp chưa cài đặt. Đang cài đặt...")
        try:
            subprocess.run([sys.executable, '-m', 'pip', 'install', 'yt-dlp'], 
                         capture_output=True, timeout=120)
            ytdlp_cmd = _shutil.which('yt-dlp')
            if not ytdlp_cmd:
                ytdlp_cmd = None  # Will use python -m
        except Exception as e:
            with state_lock:
                download_state["status"] = "failed"
                download_state["error_message"] = f"Không thể cài đặt yt-dlp: {e}"
            add_log(f"Lỗi cài đặt yt-dlp: {e}")
            job['status'] = 'failed'
            return
    
    # Ensure output directory exists
    output_dir = os.path.dirname(output_file)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    
    # Build yt-dlp command
    if ytdlp_cmd:
        cmd = [ytdlp_cmd]
    else:
        cmd = [sys.executable, '-m', 'yt_dlp']
    
    ytdlp_format = job.get('ytdlp_format') or 'bestvideo[vcodec^=avc]+bestaudio/bestvideo+bestaudio/best'
    cmd.extend([
        '-f', ytdlp_format,
        '--merge-output-format', 'mp4',
        '-o', output_file,
        '--no-playlist',
        '--no-warnings',
        '--newline',  # Progress on new lines
        '--socket-timeout', '30',
        '--retries', '10',
        '--fragment-retries', '10',
        '--user-agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    ])
    
    # Add referer if available
    referer = job.get('referer', '')
    if referer:
        cmd.extend(['--referer', referer])
    
    # Add cookies if provided in advanced options (unlocks higher qualities on BiliBili)
    cookies_str = job.get('cookies', '').strip()
    if cookies_str:
        cmd.extend(['--add-header', f'Cookie:{cookies_str}'])
    
    cmd.append(ytdlp_url)
    
    add_log(f"Chạy yt-dlp (format={ytdlp_format}): {ytdlp_url[:80]}")
    
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace',
            bufsize=1
        )
        
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            
            # Parse yt-dlp progress
            if '[download]' in line:
                # Try to extract percentage
                import re as _re
                pct_match = _re.search(r'(\d+\.?\d*)%', line)
                if pct_match:
                    pct = float(pct_match.group(1))
                    job['progress_pct'] = pct
                    with state_lock:
                        download_state["completed_segments"] = int(pct)
                        download_state["total_segments"] = 100
                    
                    # Extract speed
                    speed_match = _re.search(r'at\s+(\S+/s)', line)
                    if speed_match:
                        with state_lock:
                            download_state["speed"] = speed_match.group(1)
                    
                    # Extract ETA
                    eta_match = _re.search(r'ETA\s+(\S+)', line)
                    if eta_match:
                        with state_lock:
                            download_state["eta"] = eta_match.group(1)
                
                # Log every ~10%
                if pct_match:
                    pct = float(pct_match.group(1))
                    if pct % 10 < 1 or pct > 99:
                        add_log(f"yt-dlp: {line[:150]}")
                else:
                    add_log(f"yt-dlp: {line[:150]}")
            elif '[Merger]' in line:
                with state_lock:
                    download_state["status"] = "merging"
                add_log(f"yt-dlp: {line[:150]}")
            elif line.startswith('['):
                add_log(f"yt-dlp: {line[:150]}")
            
            # Check cancel
            if cancel_flag.is_set():
                proc.kill()
                add_log("Đã hủy download yt-dlp.")
                with state_lock:
                    download_state["status"] = "cancelled"
                job['status'] = 'cancelled'
                return
        
        proc.wait()
        
        if proc.returncode == 0:
            # Check if file exists
            if os.path.exists(output_file):
                size = os.path.getsize(output_file)
                add_log(f"✓ Download hoàn tất: {output_file} ({size / 1024 / 1024:.1f} MB)")
            else:
                # yt-dlp might add extension - find the file
                import glob
                base = os.path.splitext(output_file)[0]
                found = glob.glob(f"{base}.*")
                if found:
                    actual_file = found[0]
                    size = os.path.getsize(actual_file)
                    add_log(f"✓ Download hoàn tất: {actual_file} ({size / 1024 / 1024:.1f} MB)")
                    with state_lock:
                        download_state["output_file"] = actual_file
                else:
                    add_log(f"✓ Download hoàn tất (không tìm thấy file output)")
            
            with state_lock:
                download_state["status"] = "completed"
                download_state["completed_segments"] = 100
                download_state["total_segments"] = 100
            job['status'] = 'completed'
            job['progress_pct'] = 100
        else:
            add_log(f"yt-dlp thất bại với exit code {proc.returncode}")
            with state_lock:
                download_state["status"] = "failed"
                download_state["error_message"] = f"yt-dlp thất bại (exit code {proc.returncode})"
            job['status'] = 'failed'
            
    except Exception as e:
        with state_lock:
            download_state["status"] = "failed"
            download_state["error_message"] = f"Lỗi yt-dlp: {e}"
        add_log(f"Lỗi yt-dlp: {e}")
        job['status'] = 'failed'


def is_direct_video_url(url, headers=None, cookies=None, referer=None):
    """Detect whether URL points directly to a video file (MP4/WebM/etc.) rather than an M3U8 playlist."""
    if not url or os.path.exists(url):
        return False
    parsed = urllib.parse.urlparse(url)
    path_lower = parsed.path.lower()
    if '.m3u8' in path_lower:
        return False
    if any(path_lower.endswith(ext) for ext in ('.mp4', '.webm', '.mkv', '.mov', '.m4v')):
        return True
    # Check via HEAD request for CDN video URLs without file extension
    try:
        session = get_session(headers, cookies, referer or f"{parsed.scheme}://{parsed.netloc}/")
        resp = session.head(url, timeout=10, verify=False, allow_redirects=True)
        ct = resp.headers.get('Content-Type', '').lower()
        session.close()
        if ct.startswith('video/') or 'application/octet-stream' in ct:
            return True
    except Exception:
        pass
    return False


def process_direct_file_job(job):
    """Download a direct video file (MP4/WebM/etc.) via HTTP streaming."""
    url = job['url']
    output_file = job['output_path']
    headers = job.get('headers', {})
    cookies = job.get('cookies', '')
    referer = job.get('referer', '')

    # Ensure output file has a video extension
    root, ext = os.path.splitext(output_file)
    if not ext or ext.lower() == '.ts':
        output_file = root + '.mp4'

    with state_lock:
        download_state["status"] = "downloading"
        download_state["total_segments"] = 100
        download_state["completed_segments"] = 0
        download_state["speed"] = "0.0 MB/s"
        download_state["eta"] = 0
        download_state["error_message"] = ""
        download_state["output_file"] = output_file
        download_state["log"] = []
        download_state["current_job"] = job

    job['status'] = 'downloading'
    add_log(f"Bắt đầu tải trực tiếp tệp video: {url[:120]}")

    parsed = urllib.parse.urlparse(url)
    if not referer:
        if 'fbcdn.net' in parsed.netloc or 'cdninstagram.com' in parsed.netloc:
            referer = 'https://www.threads.com/'
        else:
            referer = f"{parsed.scheme}://{parsed.netloc}/"

    session = get_session(headers, cookies, referer)
    try:
        out_dir = os.path.dirname(output_file)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        resp = session.get(url, stream=True, timeout=60, verify=False, allow_redirects=True)
        resp.raise_for_status()

        total_bytes = int(resp.headers.get('Content-Length', 0))
        downloaded_bytes = 0
        start_time = time.time()
        last_log_pct = -10

        with state_lock:
            download_state["total_segments"] = max(1, total_bytes // 1024) if total_bytes > 0 else 100

        with open(output_file, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 64):
                if cancel_flag.is_set():
                    break
                if not chunk:
                    continue
                f.write(chunk)
                downloaded_bytes += len(chunk)

                elapsed = time.time() - start_time
                bps = downloaded_bytes / elapsed if elapsed > 0 else 0
                mbps = bps / (1024 * 1024)

                if total_bytes > 0:
                    pct = (downloaded_bytes / total_bytes) * 100
                    eta = int((total_bytes - downloaded_bytes) / bps) if bps > 0 else 0
                    completed_val = downloaded_bytes // 1024
                else:
                    pct = 0
                    eta = 0
                    completed_val = 0

                job['progress_pct'] = pct
                with state_lock:
                    download_state["completed_segments"] = completed_val
                    download_state["speed"] = f"{mbps:.2f} MB/s"
                    download_state["eta"] = eta

                if total_bytes > 0 and (pct - last_log_pct >= 20 or downloaded_bytes == total_bytes):
                    last_log_pct = pct
                    add_log(f"Đã tải {downloaded_bytes / (1024*1024):.2f}/{total_bytes / (1024*1024):.2f} MB ({pct:.1f}%) | Tốc độ: {mbps:.2f} MB/s")

        if cancel_flag.is_set():
            try:
                if os.path.exists(output_file):
                    os.remove(output_file)
            except Exception:
                pass
            with state_lock:
                download_state["status"] = "cancelled"
            add_log("Tải xuống đã bị hủy bởi người dùng.")
            job['status'] = 'cancelled'
            return

        total_size_mb = os.path.getsize(output_file) / (1024 * 1024)
        add_log(f"✓ Hoàn thành tải video: {output_file} ({total_size_mb:.2f} MB)")
        with state_lock:
            download_state["status"] = "completed"
            download_state["completed_segments"] = download_state["total_segments"]
            download_state["output_file"] = output_file
        job['status'] = 'completed'
        job['progress_pct'] = 100
    except Exception as e:
        with state_lock:
            download_state["status"] = "failed"
            download_state["error_message"] = f"Lỗi tải tệp trực tiếp: {e}"
        add_log(f"Thất bại: Lỗi tải tệp trực tiếp. {e}")
        job['status'] = 'failed'
    finally:
        session.close()


def process_job(job):
    global active_executor
    
    # Check if this job should use yt-dlp
    if job.get('use_ytdlp', False):
        return process_ytdlp_job(job)

    # Auto-route BiliBili URLs directly to yt-dlp (DASH video+audio merge)
    raw_url = job.get('url', '')
    parsed_raw = urllib.parse.urlparse(raw_url)
    netloc_raw = parsed_raw.netloc.lower()
    if any(domain in netloc_raw for domain in ('bilibili.tv', 'bilibili.com', 'b23.tv')):
        job['use_ytdlp'] = True
        job['ytdlp_url'] = raw_url
        if not job.get('referer'):
            job['referer'] = f"{parsed_raw.scheme}://{parsed_raw.netloc}/"
        return process_ytdlp_job(job)

    # Auto-extract if user submitted a Threads post URL directly
    if ('threads.com' in netloc_raw or 'threads.net' in netloc_raw) and extractor:
        add_log(f"Phát hiện liên kết Threads, tự động trích xuất video: {raw_url}")
        ext = extractor.M3U8Extractor(callback=add_log)
        ext_res = ext.extract(raw_url)
        if ext_res.success and ext_res.m3u8_url:
            job['url'] = ext_res.m3u8_url
            if ext_res.referer and not job.get('referer'):
                job['referer'] = ext_res.referer
        else:
            with state_lock:
                download_state["status"] = "failed"
                download_state["error_message"] = ext_res.error or "Không thể trích xuất video từ Threads"
            add_log(f"Thất bại: {download_state['error_message']}")
            job['status'] = 'failed'
            return

    # Check if URL is a direct video file (MP4/WebM/etc.)
    if is_direct_video_url(job['url'], job.get('headers'), job.get('cookies'), job.get('referer')):
        return process_direct_file_job(job)
    
    url = job['url']
    output_file = job['output_path']
    threads = job.get('threads', 10)
    headers = job.get('headers', {})
    cookies = job.get('cookies', '')
    referer = job.get('referer', '')
    convert_to_mp4 = job.get('convert_to_mp4', False)
    resume = job.get('resume', False)
    
    with state_lock:
        download_state["status"] = "fetching"
        download_state["total_segments"] = 0
        download_state["completed_segments"] = 0
        download_state["speed"] = 0.0
        download_state["eta"] = 0.0
        download_state["error_message"] = ""
        download_state["output_file"] = output_file
        download_state["log"] = []
        download_state["current_job"] = job
    
    job['status'] = 'downloading'
    
    add_log(f"Bắt đầu phân tích danh sách phát: {url}")
    
    try:
        m3u8_data = parse_m3u8(url, headers, cookies, referer)
        if m3u8_data['type'] == 'master':
            if m3u8_data['qualities']:
                url = m3u8_data['qualities'][0]['url']
                add_log(f"Master playlist detected. Auto-selecting highest quality: {m3u8_data['qualities'][0].get('label', 'Unknown')}")
                m3u8_data = parse_m3u8(url, headers, cookies, referer)
            else:
                raise Exception("Master playlist contains no qualities")
                
    except Exception as e:
        with state_lock:
            download_state["status"] = "failed"
            download_state["error_message"] = f"Không thể lấy file M3U8: {e}"
        add_log(f"Thất bại: Không thể lấy file M3U8. {e}")
        job['status'] = 'failed'
        return
        
    segments = m3u8_data['segments']
    encryption = m3u8_data['encryption']
    
    total = len(segments)
    with state_lock:
        download_state["total_segments"] = total
        download_state["status"] = "downloading"
    
    add_log(f"Tìm thấy {total} phân đoạn để tải xuống.")
    
    if not os.path.exists(TEMP_DIR):
        os.makedirs(TEMP_DIR, exist_ok=True)
    elif not resume:
        for f in os.listdir(TEMP_DIR):
            if f.startswith("segment_"):
                try:
                    os.remove(os.path.join(TEMP_DIR, f))
                except:
                    pass
    
    parsed_playlist = urllib.parse.urlparse(url)
    if not referer:
        referer = f"{parsed_playlist.scheme}://{parsed_playlist.netloc}/"
        
    session = get_session(headers, cookies, referer)
    
    from requests.adapters import HTTPAdapter
    max_workers = max(1, min(threads, 32))
    pool_size = max(15, max_workers)
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    if encryption and encryption.get('method') == 'AES-128':
        add_log("Phát hiện mã hóa AES-128. Đang tải key...")
        try:
            key_resp = session.get(encryption['key_url'], verify=False, timeout=30)
            key_resp.raise_for_status()
            encryption['key_bytes'] = key_resp.content
        except Exception as e:
            with state_lock:
                download_state["status"] = "failed"
                download_state["error_message"] = f"Lỗi tải encryption key: {e}"
            add_log(f"Lỗi tải encryption key: {e}")
            job['status'] = 'failed'
            return

    try:
        download_args = [(seg_url, i, total, session, encryption) for i, seg_url in enumerate(segments)]
        
        completed = 0
        failed_indices = []
        start_time = time.time()
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            active_executor = executor
            futures = {executor.submit(download_segment, arg): arg for arg in download_args}
            
            for future in concurrent.futures.as_completed(futures):
                if cancel_flag.is_set():
                    break
                    
                arg = futures[future]
                index = arg[1]
                try:
                    path, success = future.result()
                    if success:
                        completed += 1
                    else:
                        failed_indices.append(index)
                except Exception as exc:
                    add_log(f"Lỗi tải đoạn {index}: {exc}")
                    failed_indices.append(index)
                    
                elapsed = time.time() - start_time
                speed = completed / elapsed if elapsed > 0 else 0
                eta = (total - completed) / speed if speed > 0 else 0
                
                pct = (completed / total * 100) if total > 0 else 0
                job['progress_pct'] = pct
                
                with state_lock:
                    download_state["completed_segments"] = completed
                    download_state["speed"] = round(speed, 2)
                    download_state["eta"] = int(eta)
                    
                if completed % 25 == 0 or completed == total:
                    add_log(f"Đã tải {completed}/{total} phân đoạn ({pct:.1f}%) | Tốc độ: {speed:.1f} seg/s")

        if cancel_flag.is_set():
            with state_lock:
                download_state["status"] = "cancelled"
            add_log("Tải xuống đã bị hủy bởi người dùng.")
            job['status'] = 'cancelled'
            if not resume:
                cleanup_temp()
            return

        if failed_indices:
            add_log(f"Đang tải lại {len(failed_indices)} phân đoạn bị lỗi...")
            retry_args = [download_args[i] for i in failed_indices]
            failed_indices = []
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                futures = {executor.submit(download_segment, arg): arg for arg in retry_args}
                for future in concurrent.futures.as_completed(futures):
                    if cancel_flag.is_set():
                        break
                    arg = futures[future]
                    index = arg[1]
                    try:
                        path, success = future.result()
                        if success:
                            completed += 1
                            with state_lock:
                                download_state["completed_segments"] = completed
                                pct = (completed / total * 100) if total > 0 else 0
                                job['progress_pct'] = pct
                        else:
                            failed_indices.append(index)
                    except Exception as exc:
                        failed_indices.append(index)
                        
            if cancel_flag.is_set():
                with state_lock:
                    download_state["status"] = "cancelled"
                add_log("Tải xuống đã bị hủy bởi người dùng.")
                job['status'] = 'cancelled'
                if not resume:
                    cleanup_temp()
                return
                
        if failed_indices:
            add_log(f"Cảnh báo: Có {len(failed_indices)} phân đoạn không tải được. Tiến hành ghép file mặc dù có thể bị gián đoạn.")

        with state_lock:
            download_state["status"] = "merging"
        add_log("Đang tiến hành ghép các phân đoạn thành video hoàn chỉnh...")
        
        try:
            out_dir = os.path.dirname(output_file)
            if out_dir and not os.path.exists(out_dir):
                os.makedirs(out_dir, exist_ok=True)
                
            segment_files = [f for f in os.listdir(TEMP_DIR) if f.startswith("segment_") and f.endswith(".ts")]
            segment_files.sort()
            
            ts_output = output_file
            if convert_to_mp4 and not output_file.lower().endswith('.ts'):
                ts_output = output_file + '.ts'
                
            with open(ts_output, "wb") as outfile:
                for filename in segment_files:
                    file_path = os.path.join(TEMP_DIR, filename)
                    with open(file_path, "rb") as infile:
                        shutil.copyfileobj(infile, outfile)
                        
            if convert_to_mp4:
                add_log("Đang chuyển đổi sang định dạng MP4 bằng FFmpeg...")
                try:
                    mp4_output = output_file
                    if output_file.lower().endswith('.ts'):
                        mp4_output = output_file[:-3] + '.mp4'
                    convert_ts_to_mp4(ts_output, mp4_output)
                    if os.path.exists(mp4_output) and os.path.exists(ts_output):
                        os.remove(ts_output)
                    add_log(f"Đã chuyển đổi thành công: {mp4_output}")
                    output_file = mp4_output
                except Exception as e:
                    add_log(f"Lỗi chuyển đổi bằng FFmpeg: {e}")
                        
            total_size_mb = os.path.getsize(output_file) / (1024 * 1024)
            add_log(f"Hoàn thành ghép file: {output_file} ({total_size_mb:.2f} MB)")
            
            with state_lock:
                download_state["status"] = "completed"
            job['status'] = 'completed'
            job['progress_pct'] = 100
        except Exception as e:
            with state_lock:
                download_state["status"] = "failed"
                download_state["error_message"] = f"Lỗi ghép file: {e}"
            add_log(f"Lỗi ghép file: {e}")
            job['status'] = 'failed'
            
    finally:
        session.close()
        cleanup_temp()

def queue_worker():
    while True:
        queue_event.wait()
        
        job_to_run = None
        with state_lock:
            for job in download_queue:
                if job['status'] == 'queued':
                    job_to_run = job
                    break
            
            if not job_to_run:
                queue_event.clear()
                
        if job_to_run:
            cancel_flag.clear()
            process_job(job_to_run)
            
            with state_lock:
                download_state['current_job'] = None

queue_thread = threading.Thread(target=queue_worker, daemon=True)
queue_thread.start()


class DownloaderHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass
        
    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        
        if path == "/":
            self.serve_file(os.path.join(SCRATCH_DIR, "templates", "index.html"), "text/html")
        elif path == "/static/styles.css":
            self.serve_file(os.path.join(SCRATCH_DIR, "static", "styles.css"), "text/css")
        elif path == "/static/app.js":
            self.serve_file(os.path.join(SCRATCH_DIR, "static", "app.js"), "application/javascript")
        elif path == "/api/progress":
            with state_lock:
                res = download_state.copy()
                res['queue'] = download_queue
            self.send_json_response(res)
        elif path == "/api/queue":
            with state_lock:
                self.send_json_response({"jobs": download_queue})
        elif path == "/api/check_ffmpeg":
            ffmpeg_path = shutil.which('ffmpeg')
            self.send_json_response({
                "available": ffmpeg_path is not None,
                "path": ffmpeg_path
            })
        else:
            self.send_error(404, "Not Found")
            
    def do_POST(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data.decode('utf-8')) if post_data else {}
        except:
            data = {}
            
        if path == "/api/download":
            url = data.get("url")
            output_path = data.get("outputPath")
            
            if not url or not output_path:
                self.send_json_response({"success": False, "error": "Thiếu URL hoặc đường dẫn xuất file"}, 400)
                return
            
            job = {
                'id': str(uuid.uuid4()),
                'url': url,
                'output_path': output_path,
                'threads': int(data.get("threads", 10)),
                'headers': data.get("headers", {}),
                'cookies': data.get("cookies", ""),
                'referer': data.get("referer", ""),
                'convert_to_mp4': data.get("convertToMp4", False),
                'resume': data.get("resume", False),
                'use_ytdlp': data.get("use_ytdlp", False),
                'ytdlp_url': data.get("ytdlp_url", ""),
                'ytdlp_format': data.get("ytdlp_format", ""),
                'status': 'queued',
                'progress_pct': 0
            }
            
            with state_lock:
                download_queue.append(job)
                
            queue_event.set()
            
            self.send_json_response({"success": True, "jobId": job['id']})
            
        elif path == "/api/queue/add":
            url = data.get("url")
            output_path = data.get("outputPath")
            
            if not url or not output_path:
                self.send_json_response({"success": False, "error": "Thiếu URL hoặc đường dẫn xuất file"}, 400)
                return
                
            job = {
                'id': str(uuid.uuid4()),
                'url': url,
                'output_path': output_path,
                'threads': int(data.get("threads", 10)),
                'headers': data.get("headers", {}),
                'cookies': data.get("cookies", ""),
                'referer': data.get("referer", ""),
                'convert_to_mp4': data.get("convertToMp4", False),
                'resume': data.get("resume", False),
                'use_ytdlp': data.get("use_ytdlp", False),
                'ytdlp_url': data.get("ytdlp_url", ""),
                'ytdlp_format': data.get("ytdlp_format", ""),
                'status': 'queued',
                'progress_pct': 0
            }
            
            with state_lock:
                download_queue.append(job)
                
            queue_event.set()
            self.send_json_response({"success": True, "jobId": job['id']})
            
        elif path == "/api/queue/remove":
            job_id = data.get("jobId")
            removed = False
            with state_lock:
                for job in download_queue:
                    if job['id'] == job_id:
                        if job['status'] == 'downloading':
                            cancel_flag.set()
                        download_queue.remove(job)
                        removed = True
                        break
                        
            self.send_json_response({"success": removed})

        elif path == "/api/extract":
            url = data.get("url")
            if not url:
                self.send_json_response({"success": False, "error": "Missing URL"}, 400)
                return
            if not extractor:
                self.send_json_response({"success": False, "error": "Extractor module not found"}, 500)
                return
                
            try:
                ext = extractor.M3U8Extractor(callback=add_log)
                result = ext.extract(url)
                self.send_json_response(result.to_dict())
            except Exception as e:
                self.send_json_response({"success": False, "error": str(e)}, 500)
                
        elif path == "/api/probe":
            url = data.get("url")
            headers = data.get("headers", {})
            cookies = data.get("cookies", "")
            referer = data.get("referer", "")
            
            if not url:
                self.send_json_response({"success": False, "error": "Missing URL"}, 400)
                return
                
            try:
                if is_direct_video_url(url, headers, cookies, referer):
                    self.send_json_response({
                        "success": True,
                        "type": "direct_mp4",
                        "qualities": [],
                        "segment_count": 1,
                        "has_encryption": False,
                        "encryption_method": None,
                        "estimated_duration": 0
                    })
                    return
                m3u8_data = parse_m3u8(url, headers, cookies, referer)
                self.send_json_response({
                    "success": True,
                    "type": m3u8_data['type'],
                    "qualities": m3u8_data.get('qualities', []),
                    "segment_count": len(m3u8_data.get('segments', [])),
                    "has_encryption": m3u8_data.get('encryption') is not None,
                    "encryption_method": m3u8_data.get('encryption', {}).get('method') if m3u8_data.get('encryption') else None,
                    "estimated_duration": m3u8_data.get('total_duration', 0)
                })
            except Exception as e:
                self.send_json_response({"success": False, "error": str(e)}, 500)
                
        elif path == "/api/cancel":
            cancel_flag.set()
            add_log("Yêu cầu hủy từ người dùng...")
            self.send_json_response({"success": True})
        else:
            self.send_error(404, "Not Found")
            
    def serve_file(self, file_path, content_type):
        if not os.path.exists(file_path):
            self.send_error(404, "File Not Found")
            return
            
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        
        with open(file_path, "rb") as f:
            self.wfile.write(f.read())
            
    def send_json_response(self, data, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode('utf-8'))

def main():
    os.makedirs(os.path.join(SCRATCH_DIR, "templates"), exist_ok=True)
    os.makedirs(os.path.join(SCRATCH_DIR, "static"), exist_ok=True)
    
    # Check if port is specified in command line args
    port = PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass

    # Try binding to port, if it fails, try alternatives (avoiding reserved ranges)
    ports_to_try = [port, 8080, 8000, 9000, 12222, 15000]
    for p in range(12412, 12422):  # Just some extra ports
        ports_to_try.append(p)
        
    httpd = None
    actual_port = None
    
    for p in ports_to_try:
        try:
            server_address = ('', p)
            httpd = socketserver.ThreadingTCPServer(server_address, DownloaderHandler)
            actual_port = p
            break
        except OSError as e:
            if p == ports_to_try[-1]:
                print(f"Error starting server: {e}")
                sys.exit(1)
            print(f"Port {p} is busy or restricted ({e}). Trying next port...")
            
    if not httpd:
        print("Could not find any available port to bind the server.")
        sys.exit(1)

    try:
        print(f"==================================================")
        print(f"  M3U8 Downloader GUI is running on:")
        print(f"  --> http://localhost:{actual_port}")
        print(f"==================================================")
        print("Press Ctrl+C to stop the server.")
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        httpd.server_close()

if __name__ == "__main__":
    main()
