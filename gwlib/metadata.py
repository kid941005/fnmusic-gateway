# -*- coding: utf-8 -*-
"""本地曲库元数据写入：下载落盘后补齐标题/歌手/专辑/封面与来源信息。"""
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import urllib.request

from .quality import QUALITY_ORDER

LOG = logging.getLogger("fnmusic-gw.metadata")

AUDIO_EXTS = (".mp3", ".flac", ".wav", ".m4a", ".ogg", ".ape")

# 2.13.18 及以前下载文件名末尾的 8 位 guid 短码，如“晴天 - 周杰伦-1a2b3c4d.mp3”。
_SHORTCODE_RE = re.compile(r"-[0-9a-fA-F]{8}$")

_TEXT_FRAMES = {b"TIT2": "title", b"TPE1": "artist", b"TALB": "album"}


def _syncsafe(n):
    n = max(0, int(n))
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _text_frame(fid, value):
    value = str(value or "").strip()
    if not value:
        return b""
    payload = b"\x01" + value.encode("utf-16")
    return fid.encode("ascii") + struct.pack(">I", len(payload)) + b"\x00\x00" + payload


def _track_year(track):
    for key in ("year", "date"):
        raw = str(track.get(key) or "").strip()
        m = re.match(r"(\d{4})", raw)
        if m:
            return m.group(1)
    return ""


_TEXT_FRAMES.update({b"TPE2": "album_artist", b"TYER": "year", b"TRCK": "track", b"TCON": "genre"})


def _unsyncsafe(b):
    if len(b) != 4:
        return 0
    if any(x & 0x80 for x in b):
        return 0
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _txxx_frame(desc, value):
    value = str(value or "").strip()
    if not value:
        return b""
    payload = b"\x01" + desc.encode("utf-16") + b"\x00\x00" + value.encode("utf-16")
    return b"TXXX" + struct.pack(">I", len(payload)) + b"\x00\x00" + payload


def _apic_frame(data, mime="image/jpeg"):
    if not data:
        return b""
    mime = str(mime or "image/jpeg").split(";", 1)[0].strip() or "image/jpeg"
    payload = (b"\x00" + mime.encode("latin1", "replace") + b"\x00" +
               b"\x03" + b"\x00" + bytes(data))
    return b"APIC" + struct.pack(">I", len(payload)) + b"\x00\x00" + payload


def build_id3_tag(track, cover=None):
    """构造 ID3v2.3 标签。中文统一 UTF-16，兼容性最好。"""
    frames = [
        _text_frame("TIT2", track.get("title")),
        _text_frame("TPE1", track.get("artist")),
        _text_frame("TALB", track.get("album")),
        _text_frame("TPE2", track.get("album_artist") or track.get("artist")),
        _text_frame("TYER", _track_year(track)),
        _text_frame("TRCK", track.get("track") or track.get("track_no")),
        _text_frame("TCON", track.get("genre")),
        _txxx_frame("fnmusic_guid", track.get("guid")),
        _txxx_frame("fnmusic_source", track.get("platform") or track.get("source")),
        _txxx_frame("fnmusic_quality", track.get("quality")),
        _txxx_frame("fnmusic_quality_req", track.get("quality_req")),
    ]
    if cover:
        data, mime = cover
        frames.append(_apic_frame(data, mime))
    body = b"".join(f for f in frames if f)
    return b"ID3" + b"\x03\x00" + b"\x00" + _syncsafe(len(body)) + body


def _id3v2_span(data):
    """返回合法 ID3v2 标签总长度；不是合法标签返回 0。"""
    if not data or len(data) < 10 or data[:3] != b"ID3":
        return 0
    if data[3] not in (2, 3, 4) or data[4] != 0:
        return 0
    size = _unsyncsafe(data[6:10])
    if size <= 0:
        return 10
    total = 10 + size + (10 if (data[5] & 0x10) else 0)
    # 调用方可能只读了 10 字节头；这里返回声明长度，由调用方决定实际读取量。
    return total


def _iter_id3_frames(tag):
    """遍历 ID3v2 帧，兼容 v2.3 固定长度与 v2.4 synchsafe 帧长。"""
    if not tag or tag[:3] != b"ID3" or len(tag) < 10:
        return
    ver = tag[3]
    size = _unsyncsafe(tag[6:10])
    end = min(len(tag), 10 + size)
    pos = 10
    while pos + 10 <= end:
        fid = tag[pos:pos + 4]
        if not re.fullmatch(rb"[A-Z0-9]{4}", fid):
            break
        if ver == 4:
            fsize = _unsyncsafe(tag[pos + 4:pos + 8])
        else:
            fsize = int.from_bytes(tag[pos + 4:pos + 8], "big")
        if fsize < 0 or pos + 10 + fsize > end:
            break
        yield fid, tag[pos + 10:pos + 10 + fsize]
        pos += 10 + fsize


def _decode_text(payload):
    if not payload:
        return ""
    enc, body = payload[0], payload[1:]
    try:
        if enc == 0:
            return body.split(b"\x00", 1)[0].decode("latin1", "replace")
        if enc == 1:
            return body.decode("utf-16", "ignore").split("\x00", 1)[0]
        if enc == 2:
            return body.decode("utf-16-be", "ignore").split("\x00", 1)[0]
        if enc == 3:
            return body.decode("utf-8", "ignore").split("\x00", 1)[0]
    except Exception:
        return ""
    return ""


def _decode_txxx(payload):
    if not payload:
        return "", ""
    enc, body = payload[0], payload[1:]
    try:
        if enc in (1, 2):
            codec = "utf-16" if enc == 1 else "utf-16-be"
            start = 2 if body[:2] in (b"\xff\xfe", b"\xfe\xff") else 0
            # UTF-16 描述串按 2 字节码元扫描，不能直接 find 双零，
            # 否则会把 ASCII 字符的高字节当成结束符。
            pos = start
            while pos + 1 < len(body):
                if body[pos:pos + 2] == b"\x00\x00":
                    break
                pos += 2
            if pos + 1 >= len(body):
                return "", ""
            desc = body[start:pos].decode(codec, "ignore").strip("\x00\ufeff")
            val = body[pos + 2:].decode(codec, "ignore").strip("\x00\ufeff")
            return desc, val
        if enc == 3:
            parts = body.split(b"\x00", 1)
            return (parts[0].decode("utf-8", "ignore"),
                    parts[1].decode("utf-8", "ignore") if len(parts) > 1 else "")
        parts = body.split(b"\x00", 1)
        return (parts[0].decode("latin1", "replace"),
                parts[1].decode("latin1", "replace") if len(parts) > 1 else "")
    except Exception:
        return "", ""


def read_id3_tags(path):
    """读取 MP3 标签为普通字典；TXXX 以 'TXXX:<desc>' 作为键。"""
    tags = {}
    try:
        with open(path, "rb") as fh:
            head = fh.read(10)
            span = _id3v2_span(head)
            if span <= 0:
                return tags
            fh.seek(0)
            raw = fh.read(span)
    except OSError:
        return tags
    for fid, payload in _iter_id3_frames(raw):
        if fid in _TEXT_FRAMES:
            tags[_TEXT_FRAMES[fid]] = _decode_text(payload)
        elif fid == b"TXXX":
            desc, val = _decode_txxx(payload)
            if desc:
                tags["TXXX:" + desc] = val
    return tags


def read_id3_guid(path):
    return read_id3_tags(path).get("TXXX:fnmusic_guid") or ""


def _write_mp3_tags(path, track, cover=None):
    try:
        st = os.stat(path)
    except OSError:
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(10)
        audio_start = _id3v2_span(head)
    except OSError:
        return False
    if audio_start > st.st_size:
        audio_start = 0
    tag = build_id3_tag(track, cover=cover)
    fd, tmp = tempfile.mkstemp(prefix=".fnmusic-tag-", suffix=".mp3.tmp",
                               dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
            out.write(tag)
            src.seek(audio_start)
            shutil.copyfileobj(src, out, 1024 * 1024)
        try:
            os.chmod(tmp, st.st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _fetch_cover(url, timeout=4.0):
    url = str(url or "").strip()
    if not re.match(r"^https?://", url):
        return None
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "fnmusic-gateway/2.13.19",
            "Accept": "image/*",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                return None
            data = resp.read(5 * 1024 * 1024 + 1)
            if not data or len(data) > 5 * 1024 * 1024:
                return None
            if not ctype:
                ctype = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
            return data, ctype
    except Exception as exc:
        LOG.debug("cover fetch failed %s: %s", url, exc)
        return None


def _ffmpeg_bin():
    return shutil.which("ffmpeg") or ""


def _write_ffmpeg_tags(path, track, cover=None):
    """用 ffmpeg 复制音频流并重写容器标签，适用于 flac/m4a/ogg/wav。"""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        LOG.debug("skip metadata for %s: ffmpeg not found", path)
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    ext = os.path.splitext(path)[1].lower() or ".tmp"
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".fnmusic-meta-", suffix=ext, dir=directory)
    os.close(fd)
    cover_path = ""
    try:
        common = [ffmpeg, "-hide_banner", "-v", "error", "-y", "-i", path]
        if cover:
            data, mime = cover
            suffix = ".png" if "png" in str(mime).lower() else ".jpg"
            fd2, cover_path = tempfile.mkstemp(prefix=".fnmusic-cover-", suffix=suffix, dir=directory)
            with os.fdopen(fd2, "wb") as out:
                out.write(data)
            base = common + ["-i", cover_path]
        else:
            base = common
        meta = [("-metadata", "title", track.get("title")),
                ("-metadata", "artist", track.get("artist")),
                ("-metadata", "album", track.get("album")),
                ("-metadata", "album_artist", track.get("album_artist") or track.get("artist")),
                ("-metadata", "date", _track_year(track)),
                ("-metadata", "track", track.get("track") or track.get("track_no")),
                ("-metadata", "genre", track.get("genre")),
                ("-metadata", "fnmusic_guid", track.get("guid")),
                ("-metadata", "fnmusic_quality", track.get("quality")),
                ("-metadata", "fnmusic_quality_req", track.get("quality_req")),
                ("-metadata", "comment", _source_note(track))]
        args = list(base)
        if cover:
            args += ["-map", "0:a", "-map", "1:v", "-c:v", "mjpeg",
                     "-disposition:v:0", "attached_pic"]
        args += ["-map_metadata", "-1", "-c:a", "copy"]
        for flag, key, value in meta:
            value = str(value or "").strip()
            if value:
                args += [flag, key + "=" + value]
        if cover:
            args += ["-metadata:s:v", "title=Album cover",
                     "-metadata:s:v", "comment=Cover (front)"]
        args.append(tmp)
        try:
            proc = subprocess.run(args, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=120)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
        if proc.returncode != 0 and cover:
            # 某些容器（wav/ogg）不接受附加图片，退化为只写文本标签。
            plain = [x for x in common] + ["-map_metadata", "-1", "-c:a", "copy"]
            for flag, key, value in meta:
                value = str(value or "").strip()
                if value:
                    plain += [flag, key + "=" + value]
            plain.append(tmp)
            try:
                proc = subprocess.run(plain, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, timeout=120)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return False
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", "replace")[:200]
            LOG.warning("ffmpeg metadata failed for %s: %s", path, detail)
            return False
        try:
            os.chmod(tmp, st.st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp, path)
        return True
    finally:
        for leftover in (tmp, cover_path):
            if leftover:
                try:
                    os.remove(leftover)
                except OSError:
                    pass


def _source_note(track):
    source = str(track.get("platform") or track.get("source") or "").strip()
    guid = str(track.get("guid") or "").strip()
    if source and guid:
        return source + ":" + guid
    return source or guid


def write_metadata(path, track, cover_url=None, fetch_cover=True):
    """把曲目信息写入音频文件；失败只记录日志，不影响下载结果。"""
    path = str(path or "")
    if not path or not os.path.isfile(path) or not isinstance(track, dict):
        return False
    if not any(str(track.get(k) or "").strip() for k in ("title", "artist", "album")):
        return False
    try:
        ext = os.path.splitext(path)[1].lower()
        cover = _fetch_cover(cover_url if cover_url is not None else track.get("cover_url")) if fetch_cover else None
        if ext == ".mp3":
            return _write_mp3_tags(path, track, cover=cover)
        return _write_ffmpeg_tags(path, track, cover=cover)
    except Exception as exc:
        LOG.warning("write metadata failed for %s: %s", path, exc)
        return False


def _ffprobe_tags(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format_tags", "-of", "json", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        if proc.returncode != 0:
            return {}
        import json
        raw = json.loads((proc.stdout or b"{}").decode("utf-8", "replace"))
        tags = (raw.get("format") or {}).get("tags") or {}
        return {str(k).lower(): str(v) for k, v in tags.items()}
    except Exception:
        return {}


def _clean_quality(value):
    name = str(value or "").strip().lower()
    return name if name in QUALITY_ORDER else ""


def _ffprobe_audio(path):
    """返回 (codec, bitrate)；读不到时返回 ("", 0)。"""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return "", 0
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=bit_rate:stream=codec_name,bit_rate", "-of", "json", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        if proc.returncode != 0:
            return "", 0
        import json
        raw = json.loads((proc.stdout or b"{}").decode("utf-8", "replace"))
        streams = raw.get("streams") or []
        stream = streams[0] if streams else {}
        codec = str(stream.get("codec_name") or "").strip().lower()
        bitrate = 0
        for value in (stream.get("bit_rate"), (raw.get("format") or {}).get("bit_rate")):
            try:
                bitrate = int(value)
                if bitrate > 0:
                    break
            except (TypeError, ValueError):
                continue
        return codec, bitrate
    except Exception:
        return "", 0


_LOSSLESS_CODECS = {
    "flac", "alac", "ape", "wavpack", "tta", "truehd", "mlp", "shorten",
}


def _quality_from_probe(path, codec, bitrate):
    ext = os.path.splitext(str(path or ""))[1].lower()
    if codec.startswith("pcm_") or codec.startswith("dsd_") or codec in _LOSSLESS_CODECS:
        return "lossless"
    # 没有 codec 信息时，按容器判断；这些容器本身就是无损容器。
    if ext in (".flac", ".wav", ".ape"):
        return "lossless"
    if bitrate >= 256000:
        return "exhigh"
    if bitrate >= 160000:
        return "high"
    return "standard"


def read_quality(path):
    """读取文件记录的实际音质与请求音质，供升级判断。"""
    tags = read_metadata(path)

    def pick(*keys):
        for key in keys:
            value = _clean_quality(tags.get(key))
            if value:
                return value
        return ""

    return {
        "quality": pick("TXXX:fnmusic_quality", "fnmusic_quality"),
        "requested": pick("TXXX:fnmusic_quality_req", "fnmusic_quality_req"),
    }


def detect_quality(path):
    """识别落盘文件的实际音质档位。

    优先用文件内记录的 fnmusic_quality；旧文件没有标签时用 ffprobe 读 codec/bitrate，
    仍读不到再按扩展名兜底，绝不把未知 MP3 猜成无损。
    """
    recorded = read_quality(path).get("quality")
    if recorded:
        return recorded
    codec, bitrate = _ffprobe_audio(path)
    return _quality_from_probe(path, codec, bitrate)


def read_metadata(path):
    """读取现有标签，统一成 title/artist/album 等小写键。"""
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext == ".mp3":
        return read_id3_tags(path)
    return _ffprobe_tags(path)


def infer_track_from_filename(path):
    """从 '标题 - 歌手[-hash].ext' 推断标题与歌手，仅用于修复旧文件。"""
    stem = os.path.splitext(os.path.basename(str(path or "")))[0]
    stem = _SHORTCODE_RE.sub("", stem).strip()
    if not stem:
        return {}
    parts = stem.split(" - ", 1)
    track = {"title": parts[0].strip()}
    if len(parts) > 1 and parts[1].strip():
        track["artist"] = parts[1].strip()
    return track


def strip_filename_hash(path, dry_run=False):
    """去掉文件名末尾的 8 位短码；同名冲突时改用 (2)、(3) 区分。

    返回重命名后的路径；文件名没有短码或无法重命名时返回空串。
    """
    path = os.path.abspath(str(path or ""))
    if not os.path.isfile(path):
        return ""
    directory, filename = os.path.split(path)
    stem, ext = os.path.splitext(filename)
    if ext.lower() not in AUDIO_EXTS:
        return ""
    clean = _SHORTCODE_RE.sub("", stem).strip()
    if not clean or clean == stem:
        return ""
    target = os.path.join(directory, clean + ext)
    if os.path.exists(target):
        for index in range(2, 1000):
            candidate = os.path.join(directory, "%s (%d)%s" % (clean, index, ext))
            if not os.path.exists(candidate):
                target = candidate
                break
        else:
            return ""
    if dry_run:
        return target
    os.replace(path, target)
    return target


def strip_filename_hashes(directory, recursive=False, dry_run=False):
    """批量去掉目录内音频文件名的短码，返回 [(旧路径, 新路径)]。"""
    directory = str(directory or "")
    if not os.path.isdir(directory):
        return []
    renamed = []

    def handle(path):
        try:
            new_path = strip_filename_hash(path, dry_run=dry_run)
        except Exception as exc:
            LOG.warning("strip filename hash failed for %s: %s", path, exc)
            return
        if new_path:
            renamed.append((path, new_path))

    if recursive:
        for root, _dirs, files in os.walk(directory):
            for name in files:
                if os.path.splitext(name)[1].lower() in AUDIO_EXTS:
                    handle(os.path.join(root, name))
    else:
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if os.path.isfile(path) and os.path.splitext(name)[1].lower() in AUDIO_EXTS:
                handle(path)
    return renamed


def repair_file(path, track=None, overwrite=False, fetch_cover=True):
    """补齐或修正单个文件的标签；返回是否真的写入。"""
    path = str(path or "")
    if not os.path.isfile(path):
        return False
    current = read_metadata(path)
    merged = infer_track_from_filename(path)
    if isinstance(track, dict):
        merged.update({k: v for k, v in track.items() if str(v or "").strip()})
    if not overwrite:
        for key in ("title", "artist", "album", "year", "track", "genre", "cover_url"):
            if current.get(key):
                merged[key] = current[key]
    changed = any(str(current.get(k) or "") != str(merged.get(k) or "")
                  for k in ("title", "artist", "album"))
    if not changed:
        return False
    return write_metadata(path, merged, fetch_cover=fetch_cover)


def repair_directory(directory, recursive=False, overwrite=False, fetch_cover=True):
    """批量修复目录内的音频文件，返回已修复路径列表。"""
    directory = str(directory or "")
    if not os.path.isdir(directory):
        return []
    changed = []
    if recursive:
        walker = os.walk(directory)
        for root, _dirs, files in walker:
            for name in files:
                path = os.path.join(root, name)
                if os.path.splitext(name)[1].lower() in AUDIO_EXTS:
                    try:
                        if repair_file(path, overwrite=overwrite, fetch_cover=fetch_cover):
                            changed.append(path)
                    except Exception as exc:
                        LOG.warning("repair metadata failed for %s: %s", path, exc)
    else:
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if not os.path.isfile(path) or os.path.splitext(name)[1].lower() not in AUDIO_EXTS:
                continue
            try:
                if repair_file(path, overwrite=overwrite, fetch_cover=fetch_cover):
                    changed.append(path)
            except Exception as exc:
                LOG.warning("repair metadata failed for %s: %s", path, exc)
    return changed