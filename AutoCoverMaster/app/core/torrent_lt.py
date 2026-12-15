"""libtorrent 下载引擎（qBittorrent 同款内核，比 aria2c 的 BT 快很多）

优势：
  - 真正的 DHT / PEX / LSD 节点发现，能持续找到新的 peer
  - 支持 uTP + TCP 双传输，能穿透更多网络环境
  - 协议加密协商
  - 可只下视频文件，跳过种子里的广告小文件

对外只暴露 download_torrent()，进度通过 on_progress(dict) 回调，
字段与 aria2c 引擎保持一致（done/total/percent/speed/peers/seeds/has_meta）。
"""
import logging
import os
import threading
import time

from app.core.download import VIDEO_EXTS, find_largest_video, get_trackers

logger = logging.getLogger('AutoCoverMaster')

_session = None
_session_lock = threading.Lock()

# owner(任务id) -> set(handle)，用于按任务取消
_active = {}
# 已请求取消的 owner（单独记录，避免只 pause 不生效）
_cancelled = set()
_active_lock = threading.Lock()

# 只下这些文件（避免下种子里的 .png/.url/.txt 等垃圾）
_SKIP_EXTS = {
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.txt', '.url', '.nfo',
    '.htm', '.html', '.srt', '.ass', '.exe', '.lnk', '.bat', '.cmd',
}


def available():
    """libtorrent 是否可用"""
    try:
        import libtorrent  # noqa: F401
        return True
    except ImportError:
        return False


def _get_session():
    """全局共享会话（DHT 保持热，节点发现更快）"""
    global _session
    import libtorrent as lt

    with _session_lock:
        if _session is not None:
            return _session

        settings = {
            'listen_interfaces': '0.0.0.0:6881,[::]:6881',
            'enable_dht': True,
            'enable_lsd': True,
            'enable_upnp': True,
            'enable_natpmp': True,
            'connections_limit': 500,
            'active_downloads': 8,
            'download_rate_limit': 0,
            # 关键：上传限速会触发 BT 的对等惩罚（你不给别人，别人也不给你），
            # 实测 16KB/s 上传只能跑 0.7MB/s，放开后能到 12MB/s
            'upload_rate_limit': 0,
            'connections_slack': 30,
            'user_agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                           'AutoCoverMaster/1.0'),
            'alert_mask': lt.alert.category_t.error_notification
                          | lt.alert.category_t.status_notification,
            'announce_to_all_trackers': True,
            'announce_to_all_tiers': True,
            'piece_extent_affinity': True,
        }
        _session = lt.session(settings)
        logger.info('libtorrent 会话已创建')
        return _session


def cancel_owner(owner):
    """取消某任务正在进行的 BT 下载"""
    with _active_lock:
        _cancelled.add(owner)
        handles = list(_active.get(owner, ()))
        _active.pop(owner, None)
    for h in handles:
        try:
            h.pause()
        except Exception:
            pass
    if handles:
        logger.info(f'已请求取消 {len(handles)} 个 BT 任务（owner={owner}）')


def is_cancelled(owner):
    return _is_cancelled(owner)


def _is_cancelled(owner):
    with _active_lock:
        return owner in _cancelled


def _register(handle, owner):
    with _active_lock:
        _active.setdefault(owner, set()).add(handle)


def _unregister(handle, owner):
    with _active_lock:
        group = _active.get(owner)
        if group is not None:
            group.discard(handle)
            if not group:
                _active.pop(owner, None)


def _apply_trackers(handle):
    """补充公共 tracker，提高节点发现成功率"""
    try:
        trackers = get_trackers()
        if not trackers:
            return
        handle.add_tracker({'url_list': trackers})
    except Exception as e:
        logger.debug(f'添加 tracker 失败: {e}')


def _prioritize_files(handle):
    """只保留视频文件，跳过广告/图片；返回是否成功"""
    import libtorrent as lt

    try:
        info = handle.torrent_file()
        if info is None:
            return False
        files = info.files()
        priorities = []
        keep = 0
        for i in range(files.num_files()):
            path = files.file_path(i)
            ext = os.path.splitext(path)[1].lower()
            if ext in VIDEO_EXTS and ext not in _SKIP_EXTS:
                priorities.append(4)
                keep += 1
            elif ext in _SKIP_EXTS:
                priorities.append(0)
            else:
                priorities.append(1)   # 未知类型：低优先级留着

        if keep == 0:
            return False              # 没识别出视频 → 保持默认全下

        handle.prioritize_files(priorities)
        return True
    except Exception as e:
        logger.debug(f'设置文件优先级失败: {e}')
        return False


def download_torrent(magnet, save_dir, fanhao=None, log_emit=None, owner=None,
                     on_progress=None, stall_timeout=600, poll=1.0,
                     metadata_timeout=180, sequential=False):
    """下载磁力链接，返回最大视频文件路径（失败/取消返回 None）

    stall_timeout   : 无任何数据增长超过 N 秒就放弃（0=不限）
    metadata_timeout: 拿元数据的最长等待（秒）
    返回 None 时调用方通常会换下一个候选。
    """
    import libtorrent as lt

    os.makedirs(save_dir, exist_ok=True)
    sess = _get_session()

    params = lt.add_torrent_params()
    params.url = magnet
    params.save_path = save_dir
    # 限制内存占用，避免大种把内存吃满
    params.storage_mode = lt.storage_mode_t.storage_mode_sparse

    try:
        handle = sess.add_torrent(params)
    except Exception as e:
        logger.error(f'加入 BT 任务失败: {e}')
        if log_emit:
            log_emit(f'libtorrent 加入任务失败: {e}')
        return None

    if _is_cancelled(owner):          # 提交前就已经取消
        try:
            sess.remove_torrent(handle)
        except Exception:
            pass
        return None

    _register(handle, owner)
    _apply_trackers(handle)

    started = time.time() - 1
    last_done = -1
    last_change = time.time()
    last_report = 0.0
    seq_applied = False
    files_applied = False
    paused_by_cancel = False

    try:
        while True:
            # 取消检查
            if _is_cancelled(owner):
                paused_by_cancel = True
                break

            try:
                st = handle.status()
            except Exception:
                break

            now = time.time()
            has_meta = st.has_metadata
            total = st.total_wanted if has_meta else 0
            done = st.total_done if has_meta else 0
            percent = int(st.progress * 100) if has_meta else 0

            info = {
                'done': int(done),
                'total': int(total),
                'percent': percent,
                'speed': int(st.download_rate),
                'peers': int(st.num_peers),
                'seeds': int(st.num_seeds),
                'has_meta': has_meta,
            }

            if on_progress is not None:
                try:
                    on_progress(info)
                except Exception:
                    pass

            # 日志（低频）
            if log_emit is not None and now - last_report >= 30:
                last_report = now
                if not has_meta:
                    log_emit(f'获取种子信息中… 节点 {info["peers"]} · '
                             f'做种 {info["seeds"]}')
                else:
                    log_emit(
                        f'{done / 1024 ** 3:.2f}GB / {total / 1024 ** 3:.2f}GB '
                        f'({percent}%) · {st.download_rate / 1024 ** 2:.1f}MB/s · '
                        f'节点 {info["peers"]} · 做种 {info["seeds"]}')

            # 元数据到手 → 立刻做文件筛选 + 顺序下载
            if has_meta and not files_applied:
                files_applied = True
                kept = _prioritize_files(handle)
                if kept and log_emit:
                    log_emit('已跳过种子里的非视频文件（广告/图片等）')
            if has_meta and not seq_applied:
                seq_applied = True
                if sequential:
                    try:
                        handle.set_sequential_download(True)
                    except Exception:
                        pass

            # 完成
            if has_meta and st.progress >= 0.9999:
                break

            # 卡住检测
            if done != last_done:
                last_done = done
                last_change = now
            else:
                idle = now - last_change
                if not has_meta and now - started > metadata_timeout:
                    if log_emit:
                        log_emit('长时间拿不到种子元数据，放弃该候选')
                    break
                if stall_timeout and idle > stall_timeout:
                    if log_emit:
                        log_emit(f'{int(idle)} 秒没有任何数据增长 '
                                 f'(节点 {info["peers"]} 做种 {info["seeds"]})，放弃该候选')
                    break

            time.sleep(poll)
    finally:
        try:
            if not paused_by_cancel and handle.status().progress >= 0.9999:
                # 让 tracker 知道已完成
                handle.pause()
        except Exception:
            pass
        try:
            sess.remove_torrent(handle)
        except Exception:
            pass
        _unregister(handle, owner)

    if paused_by_cancel:
        return None

    # 找下载下来的最大视频文件
    video = find_largest_video(save_dir, since=started)
    if video:
        logger.info(f'libtorrent 下载完成: {video}')
        return video

    logger.warning('libtorrent 未产出视频文件')
    return None
