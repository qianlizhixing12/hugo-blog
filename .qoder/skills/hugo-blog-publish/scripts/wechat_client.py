"""
微信公众号 API 客户端

API 文档: https://developers.weixin.qq.com/doc/offiaccount/

个人订阅号可用接口:
  - token                  获取 access_token
  - draft/add              创建草稿
  - draft/delete           删除草稿
  - material/add_material  上传封面图素材，返回 media_id
  - media/uploadimg        上传正文图片，返回图片 URL

个人订阅号不可用:
  - freepublish/submit     发布草稿 (48001 api unauthorized)
"""

import json
import os
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE_URL = "https://api.weixin.qq.com/cgi-bin"
REQUEST_TIMEOUT = 30
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class WeChatAPIError(Exception):
    """微信公众号 API 调用失败。"""


def load_env(env_path: Path = ENV_FILE) -> None:
    """加载凭据，默认读取 skill 目录的 .env。"""
    load_dotenv(str(env_path))


class WeChatAPI:
    def __init__(self, appid: str | None = None, appsecret: str | None = None):
        load_env()
        self.appid = appid or os.environ.get("WECHAT_APPID", "")
        self.appsecret = appsecret or os.environ.get("WECHAT_APPSECRET", "")
        if not self.appid or not self.appsecret:
            raise WeChatAPIError(
                "缺少微信凭据: 请在 skill 目录的 .env 中设置 WECHAT_APPID 和 WECHAT_APPSECRET"
            )
        self._access_token = None
        self._token_expires = 0

    def _request(self, method: str, path: str, **kwargs) -> dict:
        # 异常信息只保留接口路径，避免 access_token 和 appsecret 随 URL 进入日志。
        try:
            resp = requests.request(
                method, BASE_URL + path, timeout=REQUEST_TIMEOUT, **kwargs
            )
        except requests.RequestException as exc:
            raise WeChatAPIError(f"请求 {path} 失败: {type(exc).__name__}") from None
        try:
            return resp.json()
        except ValueError:
            raise WeChatAPIError(
                f"请求 {path} 返回非 JSON 响应 (HTTP {resp.status_code})"
            ) from None

    def get_access_token(self) -> str:
        """获取 access_token，缓存到过期前 5 分钟。"""
        if self._access_token and time.time() < self._token_expires:
            return self._access_token

        data = self._request(
            "GET",
            "/token",
            params={
                "grant_type": "client_credential",
                "appid": self.appid,
                "secret": self.appsecret,
            },
        )
        if "access_token" not in data:
            raise WeChatAPIError(f"获取 access_token 失败: {data}")

        self._access_token = data["access_token"]
        self._token_expires = time.time() + data.get("expires_in", 7200) - 300
        return self._access_token

    def _upload_image(self, image_path: str, path: str, **params) -> dict:
        abs_path = Path(image_path)
        if not abs_path.is_absolute():
            abs_path = Path.cwd() / abs_path
        if not abs_path.is_file():
            raise WeChatAPIError(f"图片不存在: {abs_path}")

        with open(abs_path, "rb") as f:
            return self._request(
                "POST",
                path,
                params={"access_token": self.get_access_token(), **params},
                files={"media": (abs_path.name, f)},
            )

    def upload_cover_image(self, image_path: str) -> str:
        """上传封面图素材，返回 media_id。支持 jpg、png，不超过 10MB。"""
        data = self._upload_image(image_path, "/material/add_material", type="image")
        if "media_id" not in data:
            raise WeChatAPIError(f"上传封面图素材失败: {data}")
        return data["media_id"]

    def upload_article_image(self, image_path: str) -> str:
        """上传正文图片，返回可嵌入 <img src> 的图片 URL。"""
        data = self._upload_image(image_path, "/media/uploadimg")
        if "url" not in data:
            raise WeChatAPIError(f"上传文章图片失败: {data}")
        return data["url"]

    def create_draft(self, title: str, content: str, thumb_media_id: str = None) -> str:
        """
        创建草稿。
        content 必须是微信公众号兼容的 HTML。
        返回 media_id。
        """
        token = self.get_access_token()
        articles = [{
            "title": title,
            "author": "函关骑牛",
            "content": content,
            "content_source_url": "",
            "need_open_comment": 0,
            "only_fans_can_comment": 0,
            "copyright_type": 1,
            "copyright_author": "函关骑牛",
            "copyright_source_url": "",
            "statement_type": "个人观点，仅供参考",
            "need_open_recommend": 1,
            "need_open_reward": 1,
            "reward_wording": "感谢支持",
        }]
        if thumb_media_id:
            articles[0]["thumb_media_id"] = thumb_media_id

        data = self._request(
            "POST",
            "/draft/add",
            params={"access_token": token},
            data=json.dumps({"articles": articles}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        if "media_id" not in data:
            raise WeChatAPIError(f"创建草稿失败: {data}")

        return data["media_id"]

    def delete_draft(self, media_id: str) -> dict:
        """删除草稿"""
        data = self._request(
            "POST",
            "/draft/delete",
            params={"access_token": self.get_access_token()},
            data=json.dumps({"media_id": media_id}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        if data.get("errcode") != 0:
            raise WeChatAPIError(f"删除草稿失败: {data}")
        return data

    def publish_draft(self, media_id: str) -> dict:
        """
        发布草稿（「自由发布」接口）。
        个人订阅号每天只能调用 1 次（通常返回 48001）。
        """
        data = self._request(
            "POST",
            "/freepublish/submit",
            params={"access_token": self.get_access_token()},
            data=json.dumps({"media_id": media_id}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        if data.get("errcode") != 0:
            errmsg = data.get("errmsg", str(data))
            raise WeChatAPIError(f"发布失败: {errmsg} (errcode={data.get('errcode')})")

        return {"publish_id": data.get("publish_id", ""), "msg_data_id": data.get("msg_data_id", [])}

    def check_permissions(self) -> dict:
        """检查当前账号有哪些 API 权限"""
        token = self.get_access_token()
        probes = (
            ("draft_count", "GET", "/draft/count", {}),
            ("freepublish", "POST", "/freepublish/batchget", {"json": {"offset": 0, "count": 1}}),
        )

        results = {}
        for name, method, path, kwargs in probes:
            try:
                data = self._request(method, path, params={"access_token": token}, **kwargs)
                results[name] = "ok" if data.get("errcode") == 0 else data
            except WeChatAPIError as exc:
                results[name] = str(exc)

        return results


__all__ = ["WeChatAPI", "WeChatAPIError", "load_env"]
