import os
import hashlib
import threading
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

# 默认排除的目录名（微信缓存/崩溃转储/webview 档案等，与用户数据无关）
DEFAULT_EXCLUDE_DIRS = {
    "httpstorages",   # HTTPStorages 网络缓存
    "crashpad",       # 崩溃转储
    "crashpad_handler",
    "app_data",       # 内嵌浏览器/桌面组件缓存
    "backup",         # 备份目录（其中文件多为有意冗余）
    "radium",         # 内嵌浏览器 profile
    "cache",
    "caches",
    "logs",
}

# 默认排除的扩展名（微信自定义加密格式的图片/视频缓存，删除后微信无法重建）
DEFAULT_EXCLUDE_EXTS = {".dat"}

# 小文件阈值：小于该值的文件直接读全量，避免第三次 IO
SMALL_FILE_THRESHOLD = 1024 * 1024  # 1 MB

# 全量哈希阶段并行 worker 数（IO bound）
HASH_WORKERS = 8


class ScanCancelled(Exception):
    """用户主动取消扫描时抛出。"""


def calculate_hash(file_path, block_size=65536, partial=False):
    """
    计算文件哈希值。
    partial=True 时只计算前 1024 字节，用于快速筛选。
    """
    hasher = hashlib.sha256()
    try:
        with open(file_path, 'rb') as f:
            if partial:
                buf = f.read(1024)
                hasher.update(buf)
            else:
                buf = f.read(block_size)
                while len(buf) > 0:
                    hasher.update(buf)
                    buf = f.read(block_size)
        return hasher.hexdigest()
    except (OSError, IOError):
        return None


def _is_excluded(path, exclude_exts):
    """判断文件是否命中扩展名黑名单（目录黑名单已在 os.walk 剪枝时处理）。"""
    if exclude_exts:
        return os.path.splitext(path)[1].lower() in exclude_exts
    return False


def find_duplicates(scan_path, progress_callback=None, min_size=0,
                    exclude_dirs=None, exclude_exts=None,
                    fast_mode=False, cancel_event=None):
    """
    扫描目录并找出重复文件。

    参数:
        scan_path: 扫描根目录
        progress_callback: function(current, total, status_text)
        min_size: 最小文件大小(字节)，小于该值的文件直接跳过
        exclude_dirs: 排除的目录名集合(不区分大小写)，None 表示使用默认值
        exclude_exts: 排除的扩展名集合(小写含点)，None 表示使用默认值
        fast_mode: True 时跳过全量哈希，仅按 大小+头部哈希 判定(结果为疑似重复)
        cancel_event: threading.Event，置位后扫描在最近的检查点抛出 ScanCancelled

    返回格式: {hash: [path1, path2, ...]}
    """
    if exclude_dirs is None:
        exclude_dirs = DEFAULT_EXCLUDE_DIRS
    if exclude_exts is None:
        exclude_exts = DEFAULT_EXCLUDE_EXTS

    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled()

    def report(current, total, text):
        if progress_callback:
            progress_callback(current, total, text)

    # 0. 预扫描：遍历文件（walk 时就地剪枝被排除的目录）
    report(0, 0, "正在统计文件总数...")

    walk_files = []
    for root, dirnames, files in os.walk(scan_path):
        dirnames[:] = [d for d in dirnames if d.lower() not in exclude_dirs]
        for name in files:
            walk_files.append(os.path.join(root, name))

    total_files = len(walk_files)
    report(0, total_files, f"共找到 {total_files} 个候选文件，开始分析...")

    # 1. 按大小对文件进行初步分组（应用大小阈值与扩展名黑名单）
    size_groups = defaultdict(list)
    processed_count = 0

    for path in walk_files:
        check_cancel()
        if _is_excluded(path, exclude_exts):
            processed_count += 1
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            processed_count += 1
            continue
        if size >= max(min_size, 1):  # 空文件始终忽略
            size_groups[size].append(path)

        processed_count += 1
        if processed_count % 200 == 0:
            report(processed_count, total_files, "正在按大小筛选...")

    # 2. 对大小相同的文件计算哈希：
    #    - 小文件(<= 1MB)：一次读取直接算全量哈希，省掉第三次 IO
    #    - 大文件：先算头部哈希快速筛掉唯一文件
    potential_duplicates_count = sum(len(ps) for ps in size_groups.values() if len(ps) > 1)
    current_hash_processed = 0

    # key: (size, kind, hash)，kind 为 "full" 或 "partial"
    hash_groups = defaultdict(list)
    for size, paths in size_groups.items():
        if len(paths) < 2:
            continue
        for path in paths:
            check_cancel()
            h = calculate_hash(path, partial=True)
            if h:
                if size <= SMALL_FILE_THRESHOLD and not fast_mode:
                    kind = "full"
                    h = calculate_hash(path, partial=False) or h
                else:
                    kind = "partial"
                hash_groups[(size, kind, h)].append(path)

            current_hash_processed += 1
            if current_hash_processed % 20 == 0:
                p = 0.5 * total_files + 0.25 * total_files * (current_hash_processed / max(potential_duplicates_count, 1))
                report(p, total_files, "正在计算头部哈希...")

    # 3. 对头部哈希相同的大文件，并行计算全量哈希
    # key 使用 (size, hash)：fast_mode 下仅有头部哈希，不同大小的文件
    # 可能共享同一头部哈希，必须用大小隔开，避免误合并
    duplicates = defaultdict(list)
    need_full = []  # [(path, partial_hash), ...]

    for (size, kind, h), paths in hash_groups.items():
        if len(paths) < 2:
            continue
        if kind == "full" or fast_mode:
            duplicates[(size, h)].extend(paths)
        else:
            need_full.extend((p, h) for p in paths)

    if need_full:
        total_full = len(need_full)
        done_full = 0
        lock = threading.Lock()

        def hash_task(item):
            path, _ph = item
            return calculate_hash(path, partial=False)

        with ThreadPoolExecutor(max_workers=HASH_WORKERS) as executor:
            for item, h in zip(need_full, executor.map(hash_task, need_full)):
                check_cancel()
                if h:
                    with lock:
                        duplicates[(os.path.getsize(item[0]), h)].append(item[0])
                done_full += 1
                if done_full % 20 == 0:
                    pct = 0.75 * total_files + 0.25 * total_files * (done_full / total_full)
                    report(pct, total_files, "正在进行全量校验...")

    # 4. 过滤掉没有重复的文件
    return {h: paths for h, paths in duplicates.items() if len(paths) > 1}


if __name__ == "__main__":
    # 简单测试逻辑
    test_dir = "./test_folder"
    if not os.path.exists(test_dir):
        os.makedirs(test_dir)
        # 创建一些重复文件用于测试
        with open(os.path.join(test_dir, "file1.txt"), "w") as f: f.write("hello world")
        with open(os.path.join(test_dir, "file2.txt"), "w") as f: f.write("hello world")
        with open(os.path.join(test_dir, "file3.txt"), "w") as f: f.write("different content")

    results = find_duplicates(test_dir)
    print(f"找到 {len(results)} 组重复文件:")
    for h, paths in results.items():
        print(f"Hash {h[:8]}: {paths}")
