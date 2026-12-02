"""
White House Briefing Room — 美国政府官方声明（科技/AI/贸易/经济）
"""

import logging
from datetime import datetime

from bs4 import BeautifulSoup

from briefnexus.core.base import BaseCollector, NewsItem
from briefnexus.core.registry import register

logger = logging.getLogger("briefnexus.whitehouse")

WH_BASE = "https://www.whitehouse.gov"
WH_URL = f"{WH_BASE}/briefing-room/"


@register("white_house")
class WhiteHouseCollector(BaseCollector):
    source_name = "whitehouse"
    domains = ["finance", "self_driving", "semiconductor"]
    display_name = "White House"

    def crawl(self, sess) -> list[NewsItem]:
        items = []
        try:
            r = sess.get(WH_URL, timeout=30)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")

            for post in soup.select("li.wp-block-post"):
                time_el = post.find("time")
                link_el = post.find("a", href=True)

                if not link_el:
                    continue

                title = link_el.get_text(strip=True)
                url = link_el["href"]
                if not url.startswith("http"):
                    url = WH_BASE + url

                date_obj = None
                if time_el and time_el.get("datetime"):
                    try:
                        date_obj = datetime.fromisoformat(time_el["datetime"].replace("Z", "+00:00"))
                    except Exception:  # noqa: S110 — 日期解析失败则忽略，采集器兜底哲学
                        pass

                if not title:
                    continue

                item = NewsItem(title=title, url=url, source=self.display_name,
                                domain="政策", date_obj=date_obj)
                items.append(item)

        except Exception as e:
            logger.error("White House 采集失败: %s", e)

        return items
