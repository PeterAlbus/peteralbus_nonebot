from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from multi_llm_chat.daily_digest import (
    DailyDigestConfig,
    DailyDigestGroup,
    DailyDigestLimits,
    DailyDigestService,
    DigestItem,
    DigestSelection,
    FeedSource,
    HtmlSource,
    JsonNewsSource,
    SelectedDigestItem,
    WeatherReport,
    load_daily_digest_config,
    parse_anilist_items,
    parse_feed_items,
    parse_html_items,
    parse_json_news_items,
    render_digest,
    validate_selection,
)
from multi_llm_chat.models import AssistantTurn
from pydantic import ValidationError

SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 8, 25, 10, 0, tzinfo=SHANGHAI)
CHINA_WEATHER_PAGE = """
<input id="fc_24h_internal_update_time" value="2026082508">
<div id="7d"><ul><li class="sky">
  <h1>25日（今天）</h1><p class="wea">阵雨转多云</p>
  <p class="tem"><span>25</span>/<i>18℃</i></p>
</li></ul></div>
""".encode()
NMC_WEATHER_PAGE = """
<div id="day7">
  <div class="weatherWrap">
    <div class="date">08/25 <br>周二</div>
    <div class="desc">&nbsp;</div><div class="tmp">&nbsp;</div>
    <div class="tmp tmp_lte_20">18℃</div><div class="desc">多云</div>
  </div>
  <div class="weatherWrap">
    <div class="date">08/26 <br>周三</div>
    <div class="desc">小雨</div><div class="tmp">27℃</div>
    <div class="tmp">15℃</div><div class="desc">阴</div>
  </div>
</div>
""".encode()


def test_model_selection_ignores_metadata_without_weakening_business_fields():
    selection = DigestSelection.model_validate({
        "type": "json_object", "explanation": "metadata",
        "items": [{"item_id": "news-1", "text": "有效摘要", "category": "news", "url": "https://untrusted.example"}],
    })
    assert selection.model_dump() == {"items": [{"item_id": "news-1", "text": "有效摘要"}]}
    for payload in [
        {"type": "json_object"},
        {"items": "not a list"},
        {"items": [{"item_id": "news-1", "text": ""}]},
        {"items": [{"item_id": "news-1", "text": "字" * 181}]},
        {"items": [{"item_id": "news-1", "text": "https://untrusted.example"}]},
    ]:
        with pytest.raises(ValidationError):
            DigestSelection.model_validate(payload)
    with pytest.raises(ValidationError):
        DailyDigestConfig.model_validate({"groups": [], "unknown_config": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    asyncio.TimeoutError(),
    aiohttp.ClientConnectionError("connection reset"),
    aiohttp.ClientResponseError(SimpleNamespace(real_url="https://api.open-meteo.com/v1/forecast"), (), status=503),
    aiohttp.ClientResponseError(SimpleNamespace(real_url="https://api.open-meteo.com/v1/forecast"), (), status=429),
])
async def test_weather_retries_once_after_transient_error(monkeypatch, error):
    report = object()
    collect = AsyncMock(side_effect=[error, report])
    sleep = AsyncMock()
    monkeypatch.setattr("multi_llm_chat.daily_digest.collect_weather", collect)
    monkeypatch.setattr("multi_llm_chat.daily_digest.asyncio.sleep", sleep)
    service = DailyDigestService(None, DailyDigestConfig(groups=[]), Mock())
    group = DailyDigestGroup(group_id="123")
    assert await service._collect_weather_safely(None, group, NOW.date()) is report
    assert collect.await_count == 2
    sleep.assert_awaited_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("error,count", [
    (asyncio.TimeoutError(), 2),
    (aiohttp.ClientResponseError(SimpleNamespace(real_url="https://api.open-meteo.com/v1/forecast"), (), status=400), 1),
    (ValueError("invalid response"), 1),
])
async def test_weather_retry_limit_and_permanent_failures(monkeypatch, error, count):
    collect = AsyncMock(side_effect=error)
    sleep = AsyncMock()
    monkeypatch.setattr("multi_llm_chat.daily_digest.collect_weather", collect)
    monkeypatch.setattr("multi_llm_chat.daily_digest.asyncio.sleep", sleep)
    service = DailyDigestService(None, DailyDigestConfig(groups=[]), Mock())
    group = DailyDigestGroup(group_id="123", city="北京")
    assert await service._collect_weather_safely(None, group, NOW.date()) is None
    assert collect.await_count == count
    assert sleep.await_count == count - 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_page,source_id,expected_text,expected_requests",
    [
        (CHINA_WEATHER_PAGE, "china_weather", "阵雨转多云，18～25℃。（中国天气网）", 1),
        (CHINA_WEATHER_PAGE.replace(b"20260825", b"20260824"),
         "nmc_weather", "多云，最低 18℃。（中央气象台）", 2),
    ],
)
async def test_shanghai_weather_falls_back_to_valid_same_day_forecast(
    monkeypatch, first_page, source_id, expected_text, expected_requests
):
    primary = AsyncMock(side_effect=asyncio.TimeoutError())
    fallback = AsyncMock(side_effect=[first_page, NMC_WEATHER_PAGE])
    monkeypatch.setattr("multi_llm_chat.daily_digest.collect_weather", primary)
    monkeypatch.setattr("multi_llm_chat.daily_digest._fetch_bytes", fallback)
    monkeypatch.setattr("multi_llm_chat.daily_digest.asyncio.sleep", AsyncMock())
    config = DailyDigestConfig()
    service = DailyDigestService(None, config, Mock())
    group = DailyDigestGroup(group_id="123")

    report = await service._collect_weather_safely(None, group, NOW.date())

    assert report.source_id == source_id
    assert primary.await_count == 2
    assert fallback.await_count == expected_requests
    assert expected_text in render_digest(report, [], [], config.limits)


def make_item(
    item_id: str,
    category: str,
    *,
    source_name: str = "测试来源",
    title: str = "测试资讯",
    url: str | None = None,
) -> DigestItem:
    return DigestItem(
        item_id=item_id,
        category=category,
        source_id="source",
        source_name=source_name,
        title=title,
        summary="摘要",
        published_at=NOW - timedelta(hours=1),
        url=url or f"https://example.com/{item_id}",
    )


def test_daily_digest_config_only_enables_explicit_group(tmp_path: Path) -> None:
    path = tmp_path / "daily.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "timezone": "Asia/Shanghai",
                "send_time": {"hour": 10, "minute": 0},
                "groups": [
                    {
                        "group_id": "748245950",
                        "city": "上海",
                        "latitude": 31.2304,
                        "longitude": 121.4737,
                        "enabled": True,
                    }
                ],
                "limits": {},
            }
        ),
        encoding="utf-8",
    )

    config = load_daily_digest_config(path)

    assert config.send_time.hour == 10
    assert [group.group_id for group in config.groups if group.enabled] == ["748245950"]
    assert config.limits.max_ai_items == 1


def test_native_feed_is_parsed() -> None:
    source = FeedSource(
        source_id="openai_news",
        source_name="OpenAI",
        category="ai",
        url="https://openai.com/news/rss.xml",
    )
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>OpenAI</title><item>
      <title>Introducing a new model</title>
      <link>https://openai.com/index/new-model/</link>
      <description><![CDATA[<p>A useful model release.</p>]]></description>
      <pubDate>Tue, 25 Aug 2026 00:30:00 GMT</pubDate>
    </item></channel></rss>"""

    items = parse_feed_items(source, body, SHANGHAI)

    assert len(items) == 1
    assert items[0].source_id == "openai_news"
    assert items[0].title == "Introducing a new model"
    assert items[0].summary == "A useful model release."
    assert items[0].published_at.hour == 8


def test_official_page_structured_data_is_parsed() -> None:
    source = HtmlSource(
        source_id="wow_cn",
        source_name="魔兽世界国服",
        category="game",
        url="https://wow.blizzard.cn/news/",
    )
    body = """
    <html><head><script type="application/ld+json">
    {
      "@type": "NewsArticle",
      "headline": "新赛季内容更新",
      "description": "新副本与职业调整上线",
      "datePublished": "2026-08-25T08:00:00+08:00",
      "url": "/news/12345/"
    }
    </script></head><body></body></html>
    """.encode()

    items = parse_html_items(source, body, SHANGHAI)

    assert len(items) == 1
    assert items[0].title == "新赛季内容更新"
    assert items[0].url == "https://wow.blizzard.cn/news/12345/"


def test_html_date_is_not_inherited_from_unrelated_outer_container() -> None:
    source = HtmlSource(
        source_id="league_riot",
        source_name="英雄联盟官方",
        category="game",
        url="https://example.com/news/",
    )
    body = """
    <div>
      <a href="/news/old">没有日期的旧文章</a>
      <a href="/news/current">2026-08-25T08:00:00+08:00 当日版本公告</a>
    </div>
    """.encode()

    items = parse_html_items(source, body, SHANGHAI)

    assert len(items) == 1
    assert items[0].url == "https://example.com/news/current"


def test_mihoyo_public_content_api_is_parsed() -> None:
    source = JsonNewsSource(
        source_id="star_rail",
        source_name="崩坏：星穹铁道",
        category="game",
        url="https://example.com/list",
        parser="mihoyo",
        detail_url="https://sr.mihoyo.com/news/{id}",
    )
    data = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "iInfoId": 165873,
                    "sTitle": "4.5版本预下载&更新预告",
                    "sIntro": "版本预下载现已开启。",
                    "dtStartTime": "2026-08-24 14:00:00",
                }
            ]
        },
    }

    items = parse_json_news_items(source, data, SHANGHAI)

    assert len(items) == 1
    assert items[0].title == "4.5版本预下载&更新预告"
    assert items[0].url == "https://sr.mihoyo.com/news/165873"


def test_china_government_public_policy_json_is_parsed() -> None:
    source = JsonNewsSource(
        source_id="china_policy",
        source_name="中国政府网",
        category="policy",
        url="https://www.gov.cn/zhengce/zuixin/ZUIXINZHENGCE.json",
        parser="china_policy",
        detail_url="{url}",
    )
    data = [
        {
            "TITLE": "国务院关于修改住房公积金管理条例的决定",
            "SUB_TITLE": "",
            "URL": "https://www.gov.cn/zhengce/example.htm",
            "DOCRELPUBTIME": "2026-08-24",
        }
    ]

    items = parse_json_news_items(source, data, SHANGHAI)

    assert len(items) == 1
    assert items[0].source_name == "中国政府网"
    assert items[0].url == "https://www.gov.cn/zhengce/example.htm"


def test_anilist_schedule_returns_ranked_daily_airings() -> None:
    data = {
        "data": {
            "Page": {
                "airingSchedules": [
                    {
                        "airingAt": int(NOW.timestamp()),
                        "episode": 8,
                        "media": {
                            "id": 123,
                            "title": {
                                "english": "Test Anime",
                                "romaji": "Test Anime",
                                "native": "テストアニメ",
                            },
                            "siteUrl": "https://anilist.co/anime/123",
                            "popularity": 20000,
                            "averageScore": 82,
                        },
                    }
                ]
            }
        }
    }

    items = parse_anilist_items(data, NOW)

    assert [item.title for item in items] == ["Test Anime"]
    assert "第 8 话今日放送" in items[0].summary
    assert items[0].url == "https://anilist.co/anime/123"


def test_selection_enforces_one_ai_item_limit() -> None:
    candidates = [
        make_item("ai-1", "ai"),
        make_item("ai-2", "ai"),
    ]
    selection = DigestSelection(
        items=[
            SelectedDigestItem(item_id="ai-1", text="第一条 AI 更新"),
            SelectedDigestItem(item_id="ai-2", text="第二条 AI 更新"),
        ]
    )

    assert validate_selection(selection, candidates, DailyDigestLimits()) == [
        selection.items[0]
    ]


def test_selection_ignores_unknown_and_duplicate_item_ids() -> None:
    candidates = [make_item("game-1", "game")]
    selection = DigestSelection(
        items=[
            SelectedDigestItem(item_id="missing", text="不存在的候选"),
            SelectedDigestItem(item_id="game-1", text="第一次选择"),
            SelectedDigestItem(item_id="game-1", text="重复选择"),
        ]
    )

    assert validate_selection(selection, candidates, DailyDigestLimits()) == [
        selection.items[1]
    ]


@pytest.mark.asyncio
async def test_llm_selects_from_candidates_without_builtin_tools() -> None:
    calls = []

    class Provider:
        async def complete(self, **kwargs):
            calls.append(kwargs)
            return AssistantTurn(
                content=json.dumps(
                    {
                        "items": [
                            {
                                "item_id": "ai-1",
                                "text": "一个重要模型正式发布，开发者可关注其能力变化。",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )

    service = DailyDigestService(
        provider=Provider(),
        config=DailyDigestConfig(groups=[]),
        logger=SimpleNamespace(),
    )

    selected = await service._select_items([make_item("ai-1", "ai")], NOW)

    assert selected[0].item_id == "ai-1"
    assert calls[0]["request_type"] == "daily_digest"
    assert calls[0]["allow_builtin_tools"] is False
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert "tools" not in calls[0]
    prompt = json.loads(calls[0]["messages"][1]["content"])
    assert (
        "max_items 是最多可选择的数量，不是必须凑满；内容不足时应当少选或不选"
        in prompt["requirements"]
    )
    assert "每个 item_id 最多选择一次，不得重复选择" in prompt["requirements"]


def test_render_uses_fixed_title_and_direct_source() -> None:
    candidate = make_item(
        "game-1",
        "game",
        source_name="魔兽世界国服",
        url="https://wow.blizzard.cn/news/123/",
    )
    weather = WeatherReport(
        source_id="open_meteo",
        source_name="Open-Meteo",
        city="上海",
        condition="有雨",
        temperature_min=25,
        temperature_max=32,
        apparent_temperature_min=27,
        apparent_temperature_max=36,
        precipitation_probability=70,
        wind_speed_max=18,
    )

    message = render_digest(
        weather=weather,
        candidates=[candidate],
        selected=[SelectedDigestItem(item_id="game-1", text="新赛季今天上线。")],
        limits=DailyDigestLimits(),
    )

    assert message.startswith("今日日报\n\n")
    assert "通勤记得带伞" in message
    assert "魔兽世界国服：https://wow.blizzard.cn/news/123/" in message
    assert "来源异常" not in message


def test_render_drops_lowest_ranked_items_to_respect_hard_limit() -> None:
    candidates = [
        make_item(
            f"game-{index}",
            "game",
            url=f"https://example.com/{'x' * 280}/{index}",
        )
        for index in range(3)
    ]
    selected = [
        SelectedDigestItem(item_id=item.item_id, text="重要更新" * 20)
        for item in candidates
    ]
    limits = DailyDigestLimits(target_chars=600, hard_max_chars=600)

    message = render_digest(
        weather=None,
        candidates=candidates,
        selected=selected,
        limits=limits,
    )

    assert len(message) <= 600
    assert "今日天气" not in message
    assert "获取失败" not in message
    assert message.endswith("/0")
    assert not message.endswith("/2")
