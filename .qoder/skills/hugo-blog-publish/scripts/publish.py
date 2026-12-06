#!/usr/bin/env python3
"""
Hugo 博文 → 微信公众号：转换 HTML、上传图片、创建草稿并记录同步回执。

用法:
    python publish.py convert <path-to-_index.md> [--html]
    python publish.py sync <path-to-_index.md> --cover <封面路径> [--title <标题>]
    python publish.py delete-draft <media_id>
    python publish.py publish-draft <media_id>
    python publish.py check-permissions
    python publish.py check-ip

微信 API 调用由 wechat_client.py 完成，不依赖 MCP 服务器。
"""

import argparse
import html as html_mod
import json
import re
import subprocess
import sys
from pathlib import Path

from converter import convert_post
from publish_state import default_state_file, resolve_article, run_git, save_record
from wechat_client import WeChatAPI, WeChatAPIError

TITLE_MAX_BYTES = 60
IMAGE_STYLE = "max-width:100%;height:auto;display:block;margin:8px auto;"
BLOCK_IMAGE = re.compile(r"<!--WECHAT_IMG_PLACEHOLDER:(.+?):(.+?)-->")
INLINE_IMAGE = re.compile(r"<!--WECHAT_IMG:(.+?)-->(.*?)<!--/WECHAT_IMG-->")
REMOTE_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class PublishError(Exception):
    """发布流程中断，未完成本次同步。"""


def load_post(md_file: str) -> dict:
    md_path = Path(md_file)
    if not md_path.is_file():
        raise PublishError(f"文件不存在: {md_path}")
    try:
        return convert_post(str(md_path))
    except Exception as exc:
        raise PublishError(f"转换失败: {type(exc).__name__}: {exc}") from None


def resolve_image(src: str, md_dir: Path) -> Path | None:
    """解析 Markdown 中的图片路径；远程 URL 返回 None。"""
    if REMOTE_URL.match(src):
        return None
    path = Path(src)
    return path if path.is_absolute() else md_dir / path


def collect_images(result: dict) -> dict[str, Path]:
    """返回待上传图片 {Markdown 原始路径: 本地路径}，文件缺失时报错。"""
    md_dir = Path(result["source_file"]).resolve().parent
    sources = [src for src, _ in result["images"]]
    sources += [match[0] for match in INLINE_IMAGE.findall(result["content"])]
    images = {}
    for src in sources:
        if src in images:
            continue
        path = resolve_image(src, md_dir)
        if path is None:
            continue
        if not path.is_file():
            raise PublishError(f"图片不存在: {path}（Markdown 路径: {src}）")
        images[src] = path
    return images


def replace_images(content: str, url_by_src: dict[str, str]) -> str:
    def tag(match: re.Match) -> str:
        url = url_by_src.get(match[1])
        if url is None:
            return match[0]
        alt = html_mod.escape(match[2])
        return f'<img src="{url}" alt="{alt}" style="{IMAGE_STYLE}">'

    return INLINE_IMAGE.sub(tag, BLOCK_IMAGE.sub(tag, content))


def print_summary(result: dict) -> None:
    title = result["title"]
    title_bytes = len(title.encode("utf-8"))
    print(f"标题:   {title}")
    if title_bytes > TITLE_MAX_BYTES:
        print(f"        ⚠ 标题 {title_bytes} 字节，超出微信 {TITLE_MAX_BYTES} 字节限制，需截断")
    print(f"日期:   {result['date']}")
    print(f"图片:   {len(result['images'])} 张")
    for img_path, alt in result["images"]:
        print(f"        - {img_path} ({alt})")
    print(f"HTML:   {len(result['content'])} 字符")


def sync_draft(args: argparse.Namespace) -> int:
    result = load_post(args.article)
    title = args.title or result["title"]
    if not title:
        raise PublishError("文章没有标题，请用 --title 指定")
    title_bytes = len(title.encode("utf-8"))
    if title_bytes > TITLE_MAX_BYTES:
        raise PublishError(
            f"标题 {title_bytes} 字节，超过微信 {TITLE_MAX_BYTES} 字节限制: {title}。"
            "请截断后用 --title 传入"
        )

    md_dir = Path(result["source_file"]).resolve().parent
    cover = Path(args.cover)
    if not cover.is_absolute() and not cover.is_file():
        cover = md_dir / cover
    if not cover.is_file():
        raise PublishError(f"封面不存在: {cover}")
    images = collect_images(result)

    print(f"标题:   {title}（{title_bytes} 字节）")
    print(f"封面:   {cover}")
    print(f"正文图片: {len(images)} 张")

    api = WeChatAPI()
    url_by_src = {}
    for index, (src, path) in enumerate(images.items(), 1):
        print(f"[{index}/{len(images)}] 上传正文图片: {src}")
        url_by_src[src] = api.upload_article_image(str(path))
    content = replace_images(result["content"], url_by_src)

    thumb_media_id = api.upload_cover_image(str(cover))
    print("创建草稿...")
    media_id = api.create_draft(title=title, content=content, thumb_media_id=thumb_media_id)
    print(f"draft media_id: {media_id}")

    try:
        repo = Path(run_git(md_dir, "rev-parse", "--show-toplevel")).resolve()
        relative_path, _ = resolve_article(repo, str(Path(result["source_file"]).resolve()))
        state_file = default_state_file(repo)
        record = save_record(repo, relative_path, state_file, title, media_id)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise PublishError(
            f"草稿已创建（media_id: {media_id}）但同步回执写入失败: {type(exc).__name__}: {exc}"
        ) from None
    print(f"回执: 已写入 {state_file}")
    print(f"状态: 已保存至草稿箱（source_commit {record['source_commit']}）")
    return 0


def check_public_ip() -> dict:
    """获取当前公网 IPv4，用于配置微信公众号 IP 白名单。"""
    try:
        result = subprocess.run(
            ["curl", "-4", "-s", "--max-time", "10", "ifconfig.me"],
            capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        raise PublishError(f"获取公网 IP 失败: {type(exc).__name__}: {stderr.strip()}") from None
    ip = result.stdout.strip()
    if not ip:
        raise PublishError("获取公网 IP 失败: 响应为空")
    return {"ip": ip}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hugo 博文 → 微信公众号草稿箱")
    subparsers = parser.add_subparsers(dest="command", required=True)

    convert_parser = subparsers.add_parser("convert", help="转换 Markdown 并输出摘要")
    convert_parser.add_argument("article", help="_index.md 文件路径")
    convert_parser.add_argument("--html", action="store_true", help="同时输出完整 HTML")

    sync_parser = subparsers.add_parser("sync", help="上传图片、创建草稿并写入回执")
    sync_parser.add_argument("article", help="_index.md 文件路径")
    sync_parser.add_argument("--cover", required=True, help="封面图片路径")
    sync_parser.add_argument("--title", help="草稿标题，默认使用 frontmatter 的 title")

    delete_parser = subparsers.add_parser("delete-draft", help="按 media_id 删除草稿（不可恢复）")
    delete_parser.add_argument("media_id")

    publish_parser = subparsers.add_parser("publish-draft", help="调用自由发布接口（个人订阅号返回 48001）")
    publish_parser.add_argument("media_id")

    subparsers.add_parser("check-permissions", help="检查草稿与发布接口权限")
    subparsers.add_parser("check-ip", help="获取当前公网 IPv4")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "convert":
            result = load_post(args.article)
            print(f"=== 转换博文: {args.article} ===")
            print_summary(result)
            if args.html:
                print("\n=== HTML ===")
                print(result["content"])
        elif args.command == "sync":
            return sync_draft(args)
        elif args.command == "delete-draft":
            print(json.dumps(WeChatAPI().delete_draft(args.media_id), ensure_ascii=False))
        elif args.command == "publish-draft":
            print(json.dumps(WeChatAPI().publish_draft(args.media_id), ensure_ascii=False))
        elif args.command == "check-permissions":
            print(json.dumps(WeChatAPI().check_permissions(), ensure_ascii=False, indent=2))
        elif args.command == "check-ip":
            print(json.dumps(check_public_ip(), ensure_ascii=False))
    except (PublishError, WeChatAPIError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
