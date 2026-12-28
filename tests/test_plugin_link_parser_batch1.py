from __future__ import annotations

import json

from plugins.link_parser.parsers import allcpp, nga, weibo, zhihu
from plugins.link_parser.service import match_parser


class FakeResponse:
    def __init__(
        self,
        *,
        body: bytes = b"",
        url: str = "",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.body = body
        self.url = url
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/html; charset=utf-8"}

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class FakeClient:
    def __init__(self, responses: list[tuple[str, FakeResponse]] | None = None) -> None:
        self.responses = responses or []
        self.calls: list[dict[str, object]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        for marker, response in self.responses:
            if marker in url:
                return response
        return FakeResponse(body=b"", url=url)


def _context(**config) -> dict[str, object]:
    return {
        "headers": {"User-Agent": "test-agent", "Cookie": "secret=1"},
        "config": {"timeout_seconds": 10, **config},
        "platform_config": {},
    }


def test_batch1_url_matching() -> None:
    assert match_parser("https://weibo.com/123456/AbCdEf").code == "weibo"
    assert match_parser("https://video.weibo.com/show?fid=1034:5145615399845897").code == "weibo"
    assert match_parser("https://zhuanlan.zhihu.com/p/123456").code == "zhihu"
    assert match_parser("https://www.zhihu.com/question/1/answer/2").code == "zhihu"
    assert match_parser("https://bbs.nga.cn/read.php?tid=123456").code == "nga"
    assert match_parser("https://ngabbs.com/read.php?tid=123456").code == "nga"
    assert match_parser("https://www.allcpp.cn/d/123.do").code == "allcpp"
    assert match_parser("https://www.allcpp.cn/w/456.do").code == "allcpp"
    assert match_parser("https://icp.red/WmBvrs8XK").code == "allcpp"


def test_weibo_status_fixture() -> None:
    payload = {
        "ok": 1,
        "data": {
            "user": {
                "id": 42,
                "screen_name": "微博作者",
                "profile_image_url": "https://img.example/avatar.jpg",
            },
            "text": "正文<br />第二行",
            "bid": "AbCdEf",
            "created_at": "Thu Oct 02 14:39:33 +0800 2025",
            "pics": [{"large": {"url": "https://img.example/1.jpg"}}],
            "page_info": None,
        },
    }
    client = FakeClient(
        [
            (
                "m.weibo.cn/statuses/show",
                FakeResponse(
                    body=json.dumps(payload).encode(),
                    headers={"content-type": "application/json"},
                ),
            )
        ]
    )

    result = weibo.parse("https://m.weibo.cn/status/5007452630158934", _context(), client)

    assert result.title == ""
    assert result.author == "微博作者"
    assert result.text == "正文\n第二行"
    assert result.timestamp == 1759387173
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/1.jpg"
    # 状态接口不再携带 Cookie，避免登录态被跳转带出。
    assert "Cookie" not in client.calls[0]["headers"]


def test_zhihu_article_fixture() -> None:
    initial = {
        "initialState": {
            "entities": {
                "articles": {
                    "123456": {
                        "title": "知乎标题",
                        "content": (
                            "<p>第一段</p><p>第二段</p>"
                            '<img src="https://pic1.zhimg.com/a.jpg">'
                        ),
                        "excerpt": "摘要",
                        "author": {
                            "name": "知乎作者",
                            "avatarUrl": "https://pic1.zhimg.com/avatar.jpg",
                        },
                        "created": 1700000000,
                    }
                }
            }
        }
    }
    page = (
        '<html><script id="js-initialData" type="text/json">'
        + json.dumps(initial, ensure_ascii=False)
        + "</script></html>"
    )
    client = FakeClient(
        [("zhuanlan.zhihu.com/p/123456", FakeResponse(body=page.encode()))]
    )

    result = zhihu.parse("https://zhuanlan.zhihu.com/p/123456", _context(), client)

    assert result.title == "知乎标题"
    assert result.author == "知乎作者"
    assert "第一段" in result.text and "第二段" in result.text
    assert result.timestamp == 1700000000
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://pic1.zhimg.com/a.jpg"
    assert result.media[0].headers.get("Referer") == "https://www.zhihu.com/"


def test_zhihu_answer_fixture() -> None:
    initial = {
        "initialState": {
            "entities": {
                "questions": {"1": {"title": "问题标题"}},
                "answers": {
                    "2": {
                        "content": (
                            "<p>回答正文</p>"
                            '<img src="https://pic1.zhimg.com/b.jpg">'
                        ),
                        "excerpt": "摘要",
                        "author": {"name": "回答者"},
                        "createdTime": 1700000001,
                    }
                },
            }
        }
    }
    page = (
        '<html><script id="js-initialData" type="text/json">'
        + json.dumps(initial, ensure_ascii=False)
        + "</script></html>"
    )
    client = FakeClient(
        [("zhihu.com/question/1/answer/2", FakeResponse(body=page.encode()))]
    )

    result = zhihu.parse(
        "https://www.zhihu.com/question/1/answer/2", _context(), client
    )

    assert result.title == "问题标题"
    assert result.author == "回答者"
    assert "回答正文" in result.text
    assert result.media[0].url == "https://pic1.zhimg.com/b.jpg"


def test_nga_thread_fixture() -> None:
    page = """
    <html><body>
    <a id="postsubject0" href="/read.php?tid=123456">NGA标题</a>
    <a id="postauthor0" href="nuke.php?func=ucp&uid=42">作者</a>
    <script>commonui.userInfo.setAll({"42": {"username": "NGA作者"}});</script>
    <span id="postdate0">2024-05-06 07:08</span>
    <div class="postcontent" id="postcontent0">
      正文[img]./mon_123.jpg[/img][b]加粗[/b]
    </div>
    </body></html>
    """
    client = FakeClient(
        [("bbs.nga.cn/read.php", FakeResponse(body=page.encode()))]
    )

    result = nga.parse("https://bbs.nga.cn/read.php?tid=123456", _context(), client)

    assert result.title == "NGA标题"
    assert result.author == "NGA作者"
    assert "正文" in result.text and "加粗" in result.text
    assert "[img]" not in result.text
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.nga.cn/attachments/mon_123.jpg"
    assert result.media[0].headers.get("Referer") == "https://bbs.nga.cn/"
    assert result.timestamp is not None


def test_allcpp_exhibit_fixture() -> None:
    page = """
    <html><body>
    <h1 class="djs-info-title">CPP展品</h1>
    <a class="djs-info-cover" href="//imagecdn3.allcpp.cn/upload/cover.jpg">
      <img src="//imagecdn3.allcpp.cn/upload/cover.jpg">
    </a>
    <ul class="djs-info-tag"><li>标签A</li><li>标签B</li></ul>
    <div id="djs-create-user" title="CPP作者">上传人</div>
    <div class="djs-tab-box info-detail">
      <p>展品简介</p>
      <img src="/uupload/image/sample.jpg">
    </div>
    </body></html>
    """
    gallery = [
        {"works": {"pics": [{"pic": {"picUrl": "/upload/gallery.jpg"}}]}}
    ]
    client = FakeClient(
        [
            ("allcpp.cn/d/123.do", FakeResponse(body=page.encode())),
            (
                "contribute/getList.do",
                FakeResponse(
                    body=json.dumps(gallery).encode(),
                    headers={"content-type": "application/json"},
                ),
            ),
        ]
    )

    result = allcpp.parse("https://www.allcpp.cn/d/123.do", _context(), client)

    assert result.title == "CPP展品"
    assert result.author == "CPP作者"
    assert "展品简介" in result.text
    urls = [media.url for media in result.media]
    assert "https://imagecdn3.allcpp.cn/upload/cover.jpg" in urls
    assert "https://imagecdn3.allcpp.cn/uupload/image/sample.jpg" in urls
    assert "https://imagecdn3.allcpp.cn/upload/gallery.jpg" in urls


def test_allcpp_work_fixture() -> None:
    work = {
        "id": 456,
        "name": "CPP图文",
        "user": {"nickname": "图文作者", "face": {"picUrl": "/face/avatar.jpg"}},
        "theme": "主题",
        "type": 0,
        "hotCount": 12,
        "tags": [{"tag": "标签"}],
        "foreword": "前言",
        "content": '<p>正文</p><img src="/uupload/image/body.jpg">',
        "pics": [{"pic": {"picUrl": "/upload/pic.jpg"}}],
    }
    client = FakeClient(
        [
            (
                "works.allcpp.cn/rest/works/456",
                FakeResponse(
                    body=json.dumps(work).encode(),
                    headers={"content-type": "application/json"},
                ),
            )
        ]
    )

    result = allcpp.parse("https://www.allcpp.cn/w/456.do", _context(), client)

    assert result.title == "CPP图文"
    assert result.author == "图文作者"
    assert "正文" in result.text
    urls = [media.url for media in result.media]
    assert "https://imagecdn3.allcpp.cn/uupload/image/body.jpg" in urls
    assert "https://imagecdn3.allcpp.cn/upload/pic.jpg" in urls
