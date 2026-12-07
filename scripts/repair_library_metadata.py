# -*- coding: utf-8 -*-
"""修复本地曲库旧文件的元数据：从文件名推断标题/歌手，补齐 ID3/Vorbis 标签。

用法：
    python scripts/repair_library_metadata.py
    python scripts/repair_library_metadata.py --dir /path/to/music --recursive
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from gwlib import metadata  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="修复本地曲库元数据")
    parser.add_argument("--dir", default=os.environ.get("GW_DOWNLOAD_DIR") or os.path.join(HERE, "music"),
                        help="曲库目录（默认 GW_DOWNLOAD_DIR 或 ./music）")
    parser.add_argument("--recursive", action="store_true", help="递归子目录")
    parser.add_argument("--overwrite", action="store_true", help="用文件名推断结果覆盖已有标题/歌手")
    parser.add_argument("--rename", action="store_true", help="去掉文件名末尾的 8 位 guid 短码")
    parser.add_argument("--no-cover", action="store_true", help="不尝试补封面")
    args = parser.parse_args()

    directory = os.path.abspath(os.path.expanduser(args.dir))
    if not os.path.isdir(directory):
        print("目录不存在: %s" % directory)
        return 2
    if args.rename:
        renamed = metadata.strip_filename_hashes(directory, recursive=args.recursive)
        print("已重命名 %d 个文件" % len(renamed))
        for old_path, new_path in renamed:
            print("  %s -> %s" % (old_path, new_path))
    changed = metadata.repair_directory(
        directory, recursive=args.recursive,
        overwrite=args.overwrite, fetch_cover=not args.no_cover)
    print("已修复 %d 个文件" % len(changed))
    for path in changed:
        print("  " + path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
