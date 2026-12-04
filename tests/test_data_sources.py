"""数据源的测试：国内行情源直连、坏接口自动暂停、本地搜索、腾讯行情和分时、新浪板块、话题资讯。都不联网。"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import app as market

STOCKS_CSV = """symbol,code,exchange,name,industry,cnspell,list_status
600519.SH,600519,SH,贵州茅台,白酒,GZMT,L
000858.SZ,000858,SZ,五粮液,白酒,WLY,L
600702.SH,600702,SH,舍得酒业,白酒,SDJY,L
000004.SZ,000004,SZ,国华退,软件服务,GHT,D
830799.BJ,830799,BJ,艾融软件,软件服务,ARRJ,L
"""
SINA_ROW = {"symbol": "sz300750", "code": "300750", "name": "宁德时代", "trade": "227.78", "changepercent": -2.9,
            "volume": 45835400, "amount": 10455470000, "mktcap": 105399500, "turnoverratio": 1.08}


def tencent_line(code, name, price, volume, amount, market_cap, pe=21.61):
    """按腾讯行情的字段位置造一行：3 现价，4 昨收，30 时间，35 现价/量/额，36 成交量，38 换手，45 总市值（亿），52 动态市盈率。"""
    fields = [""] * 88
    fields[:6] = ["1", name, code, str(price), str(round(price - 1, 2)), str(round(price - 0.5, 2))]
    fields[30:39] = ["20261120150003", "1.00", "1.75", str(price + 1), str(price - 2), f"{price}/{volume}/{amount}",
                     str(volume), str(round(amount / 1e4)), "0.54"]
    fields[43], fields[45], fields[52] = "3.00", str(market_cap), str(pe)
    return f'v_{"sh" if code.startswith("6") else "sz"}{code}="{"~".join(fields)}";'


def json_response(payload):
    response = Mock()
    response.json.return_value = payload
    return response


class RoutingTests(unittest.TestCase):
    def test_domestic_sources_bypass_the_proxy(self):
        with patch.dict(os.environ):
            os.environ.pop("STOCK_USE_PROXY", None)
            for url in ("https://hq.sinajs.cn/list=sh600519", "https://qt.gtimg.cn/q=sh600519",
                        "https://push2.eastmoney.com/api/qt/stock/get", "https://www.cninfo.com.cn/new/data/szse_stock.json"):
                self.assertIs(market.session_for(url), market._DIRECT, url)
            for url in ("https://news.google.com/rss/search", "https://sina.com.cn.example.com/", "https://evilsinajs.cn/"):
                self.assertIs(market.session_for(url), market._PROXIED, url)
            os.environ["STOCK_USE_PROXY"] = "1"  # 用户可以改回走代理
            self.assertIs(market.session_for("https://hq.sinajs.cn/list=sh600519"), market._PROXIED)
        self.assertFalse(market._DIRECT.trust_env)
        self.assertTrue(market._PROXIED.trust_env)

    def test_failures_are_counted_per_endpoint_not_per_stock(self):
        key = market.source_key("https://finance.sina.com.cn/realstock/company/sh600519/qfq.js")
        self.assertEqual(key, "finance.sina.com.cn/realstock/company/*/qfq.js")
        self.assertEqual(key, market.source_key("https://finance.sina.com.cn/realstock/company/sz000001/qfq.js"))
        self.assertEqual(market.source_key("https://qt.gtimg.cn/q=sh600519,sz000001"), "qt.gtimg.cn/*")
        self.assertNotEqual(market.source_key("https://push2.eastmoney.com/api/qt/clist/get"),
                            market.source_key("https://push2.eastmoney.com/api/qt/stock/get"))


class SourcePauseTests(unittest.TestCase):
    def setUp(self):
        market._source_health.clear()

    def tearDown(self):
        market._source_health.clear()

    def test_repeated_failures_pause_only_that_endpoint(self):
        broken = "https://push2.eastmoney.com/api/qt/clist/get"
        with patch.object(market._DIRECT, "get", side_effect=requests.ConnectionError("502")) as get, \
             patch.object(market.time, "sleep"):
            for _ in range(market.SOURCE_FAILURE_LIMIT):
                self.assertIsNone(market.http_get(broken)[0])
            calls = get.call_count
            response, error = market.http_get(broken)
        self.assertIsNone(response)
        self.assertIn("SourcePaused", error)
        self.assertEqual(get.call_count, calls)  # 暂停期间不再联网白等
        ok = Mock()
        with patch.object(market._DIRECT, "get", return_value=ok):
            self.assertIs(market.http_get("https://push2.eastmoney.com/api/qt/stock/get")[0], ok)  # 同域名别的接口照常

    def test_pause_expires_and_a_success_resets_the_count(self):
        url = "https://qt.gtimg.cn/q=sh600519"
        key = market.source_key(url)
        for _ in range(market.SOURCE_FAILURE_LIMIT):
            market.record_source(key, "Timeout")
        self.assertTrue(market.source_paused(key))
        market._source_health[key]["paused_until"] = market.time.monotonic() - 1  # 暂停时间到了
        ok = Mock()
        with patch.object(market._DIRECT, "get", return_value=ok):
            self.assertIs(market.http_get(url)[0], ok)
        self.assertEqual(market._source_health[key]["failures"], 0)

    def test_not_found_does_not_pause_but_server_errors_do(self):
        def failing(status):
            response = Mock()
            response.raise_for_status.side_effect = requests.HTTPError(response=Mock(status_code=status))
            return response
        url = "https://finance.sina.com.cn/realstock/company/sh600519/qfq.js"
        with patch.object(market._DIRECT, "get", return_value=failing(404)):
            for _ in range(5):
                market.http_get(url)
        self.assertFalse(market.source_paused(market.source_key(url)))
        with patch.object(market._DIRECT, "get", return_value=failing(503)):
            for _ in range(market.SOURCE_FAILURE_LIMIT):
                market.http_get(url)
        self.assertTrue(market.source_paused(market.source_key(url)))

    def test_sources_route_shows_paused_endpoints(self):
        key = market.source_key("https://push2.eastmoney.com/api/qt/clist/get")
        for _ in range(market.SOURCE_FAILURE_LIMIT):
            market.record_source(key, "HTTPError: 502 Server Error")
        data = market.app.test_client().get("/api/sources").get_json()
        row = next(row for row in data["sources"] if row["endpoint"] == key)
        self.assertTrue(row["paused"])
        self.assertEqual(row["failures"], market.SOURCE_FAILURE_LIMIT)
        self.assertIn("502", row["last_error"])


class LocalSearchTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()
        self.directory = tempfile.TemporaryDirectory()
        path = Path(self.directory.name) / "stocks.csv"
        path.write_text(STOCKS_CSV, encoding="utf-8")
        self.patcher = patch.object(market, "LOCAL_STOCK_LIST", path)
        self.patcher.start()
        market._local_stocks.update(mtime=None, rows=[])

    def tearDown(self):
        self.patcher.stop()
        self.directory.cleanup()
        market._local_stocks.update(mtime=None, rows=[])

    def test_names_codes_and_pinyin_need_no_network(self):
        with patch.object(market, "http_get", side_effect=AssertionError("no network expected")):
            self.assertEqual([s["code"] for s in market.search_stocks("茅台")], ["600519"])
            self.assertEqual(market.search_stocks("gzmt")[0]["name"], "贵州茅台")
            self.assertEqual(market.search_stocks("WL")[0]["name"], "五粮液")
            self.assertEqual(market.search_stocks("600519"),
                             [{"code": "600519", "market": 1, "name": "贵州茅台", "full_code": "SH600519"}])
            self.assertEqual([s["code"] for s in market.search_stocks("酒")], ["600702"])

    def test_delisted_and_beijing_stocks_are_left_out(self):
        rows = market.local_stock_list()
        self.assertEqual({row["code"] for row in rows}, {"600519", "000858", "600702"})
        with patch.object(market, "http_get", return_value=(None, "offline")) as upstream:
            self.assertEqual(market.search_stocks("国华"), [])
        self.assertEqual(upstream.call_count, 1)  # 本地没有，再问新浪

    def test_exact_name_ranks_before_partial_matches(self):
        results = market.search_local_stocks("五粮液")
        self.assertEqual(results[0]["code"], "000858")


class TencentTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()
        market._source_health.clear()

    def test_quote_units_match_eastmoney(self):
        line = tencent_line("688981", "中芯国际", 125.46, 71848002, 8827798486, 10742.44)
        fields = line.split('"')[1].split("~")
        quote = market.tencent_quote(fields)
        self.assertEqual(quote["volume"], 718480)  # 科创板是股，换成手
        self.assertEqual(quote["amount"], 8827798486)
        self.assertAlmostEqual(quote["market_cap"], 1.074244e12)
        self.assertEqual((quote["pe"], quote["turnover"], quote["change_pct"]), (21.61, 0.54, 1.75))
        self.assertEqual(quote["quote_time"], "2026-11-20 15:00:03")
        main_board = market.tencent_quote(tencent_line("600519", "贵州茅台", 1485.75, 67229, 9796311852, 18573.09)
                                          .split('"')[1].split("~"))
        self.assertEqual(main_board["volume"], 67229)  # 主板本来就是手

    def test_batch_quotes_prefer_tencent_and_fill_gaps_from_eastmoney(self):
        def fake_get(url, params=None, **kwargs):
            if "gtimg" in url:
                return Mock(text=tencent_line("600519", "贵州茅台", 1485.75, 67229, 9796311852, 18573.09)), None
            if "ulist" in url:
                return json_response({"rc": 0, "data": {"diff": [{"f12": "000001", "f14": "平安银行", "f2": 12.22, "f3": 1.5,
                                                                   "f5": 2134989, "f6": 2.58e9, "f7": 1.1, "f20": 2.37e11}]}}), None
            raise AssertionError(url)

        with patch.object(market, "http_get", side_effect=fake_get) as upstream:
            quotes = market.batch_quotes(["600519", "000001"])
        self.assertEqual(set(quotes), {"600519", "000001"})
        self.assertEqual(set(quotes["600519"]), set(market.EM_STOCK_FIELDS))
        self.assertEqual(quotes["600519"]["market_cap"], 18573.09e8)
        eastmoney = [call for call in upstream.call_args_list if "ulist" in call.args[0]]
        self.assertEqual(eastmoney[0].kwargs["params"]["secids"], "0.000001")  # 只问腾讯缺的那只

    def test_stock_info_takes_valuation_from_tencent(self):
        sina = ",".join(["贵州茅台", "1450.89", "1460.21", "1485.75", "1489.09", "1423.90", "1485.75", "1485.77",
                         "6722900", "9796311852", *["0"] * 20, "2026-11-20", "15:00:03", "00"])

        def fake_get(url, params=None, **kwargs):
            if "sinajs" in url:
                return Mock(text=f'var hq_str_sh600519="{sina}";'), None
            if "gtimg" in url:
                return Mock(text=tencent_line("600519", "贵州茅台", 1485.75, 67229, 9796311852, 18573.09)), None
            raise AssertionError(f"东方财富不该被调用: {url}")

        with patch.object(market, "http_get", side_effect=fake_get):
            info = market.get_stock_info(1, "600519")
        self.assertEqual((info["quote_source"], info["metrics_source"]), ("新浪财经", "腾讯财经"))
        self.assertEqual((info["price"], info["pe"], info["turnover_rate"]), (1485.75, 21.61, 0.54))
        self.assertEqual(info["market_cap"], 18573.09e8)

    def test_minutes_become_per_minute_lots_within_trading_sessions(self):
        body = {"data": {"sh688981": {"data": {"date": "20261120", "data": [
            "0930 119.70 637209 76273917.00", "0931 120.00 737209 88273917.00",
            "1500 125.46 71848002 8827798486.00", "1506 125.46 71864483 8829866192.26"]},
            "qt": {"sh688981": ["1", "中芯国际", "688981", "125.46", "122.24"]}}}}
        parsed = market.parse_tencent_minutes(body, "sh688981")
        self.assertEqual([m["time"] for m in parsed["minutes"]],
                         ["2026-11-20 09:30", "2026-11-20 09:31", "2026-11-20 15:00"])  # 收盘后的固定价格交易不算
        self.assertEqual([m["volume"] for m in parsed["minutes"][:2]], [6372, 1000])
        self.assertAlmostEqual(parsed["minutes"][0]["avg_price"], 119.7, places=2)
        self.assertEqual((parsed["preclose"], parsed["name"], parsed["trade_date"]), (122.24, "中芯国际", "2026-11-20"))
        self.assertIsNone(market.parse_tencent_minutes({"data": {}}, "sh688981"))

    def test_intraday_uses_tencent_first(self):
        body = {"data": {"sh600519": {"data": {"date": "20261120", "data": ["0930 1450.89 235 34095914.67"]},
                                      "qt": {"sh600519": ["1", "贵州茅台", "600519", "1485.75", "1460.21"]}}}}
        with patch.object(market, "http_get", return_value=(json_response(body), None)) as upstream:
            data = market.get_intraday(1, "600519")
        self.assertEqual(upstream.call_count, 1)
        self.assertEqual((data["source"], data["code"], data["minutes"][0]["volume"]), ("腾讯财经分时", "600519", 235))


class BoardTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()

    def test_trending_skips_tags_that_are_not_themes(self):
        names = {"gn_gtdc": "固态电池", "gn_jjzc": "基金重仓", "gn_cdp": "超大盘", "gn_hgdr": "含GDR",
                 "gn_shbd": "上海本地", "gn_zjcg": "证金持股", "gn_yjyz": "业绩预升"}
        text = "var S_Finance_bankuai_class = {" + ",".join(
            f'"{code}":"{code},{name},10,1,0,2.5,1,300000000,sh600000,1,1,1,测试"' for code, name in names.items()) + "};"
        with patch.object(market, "http_get", return_value=(Mock(text=text), None)):
            boards = market.fetch_trending_boards()
        self.assertEqual([board["name"] for board in boards], ["固态电池"])
        self.assertEqual((boards[0]["change_pct"], boards[0]["amount"]), (2.5, 300000000))

    def test_board_members_come_from_sina_and_old_codes_are_ignored(self):
        beijing = {**SINA_ROW, "code": "830799", "symbol": "bj830799"}
        with patch.object(market, "sina_node_rows", return_value=[SINA_ROW, beijing]) as rows:
            stocks = market.get_concept_stocks("gn_gtdc", top_n=8)
        rows.assert_called_once_with("gn_gtdc", 8, "mktcap")
        self.assertEqual([stock["code"] for stock in stocks], ["300750"])
        self.assertEqual(stocks[0]["market_cap"], 105399500 * 1e4)
        self.assertEqual(market.get_concept_stocks("BK1173"), [])

    def test_hot_topics_with_old_eastmoney_codes_are_found_by_name(self):
        snapshot = {"topics": [{"name": "固态电池", "code": "BK1173", "change_pct": 2.5}]}
        with patch.object(market, "get_hot_news", return_value=snapshot), \
             patch.object(market, "search_concepts", return_value=[{"code": "gn_gtdc", "name": "固态电池", "score": 1.0}]), \
             patch.object(market, "get_concept_stocks", return_value=[{"code": "300750", "name": "宁德时代"}]) as members:
            topics, stocks = market.hot_topic_universe()
        members.assert_called_once_with("gn_gtdc", top_n=market.PICK_PER_TOPIC)
        self.assertEqual((topics[0]["name"], stocks[0]["code"]), ("固态电池", "300750"))


class TopicNewsTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()

    def test_rate_limited_news_search_is_retried_once(self):
        today = datetime.now(market.CHINA_TZ).strftime("%a, %d %b %Y 08:00:00 GMT")
        rss = ('<rss><channel><item><title>白酒板块下挫 - 测试财经</title><link>https://example.com/a</link>'
               f'<pubDate>{today}</pubDate><source>测试财经</source></item></channel></rss>').encode()
        limited = (None, "HTTPError: 429 Client Error: Too Many Requests for url: https://news.google.com/rss/search")
        with patch.object(market, "http_get", side_effect=[limited, (Mock(content=rss), None)]) as upstream, \
             patch.object(market.time, "sleep") as sleep:
            news = market.search_topic_news("白酒")
        self.assertEqual(news[0]["title"], "白酒板块下挫")
        self.assertEqual(upstream.call_count, 2)
        sleep.assert_called_once()

    def test_google_news_is_the_primary_source(self):
        article = {"title": "白酒板块走强", "summary": "", "url": "https://example.com/a", "date": "2026-11-20", "source": "测试"}
        with patch.object(market, "search_topic_news", return_value=[article]):
            result = market.topic_news("白酒")
        self.assertEqual((result["em_news"], result["news_status"]), ([article], "ok"))

    def test_falls_back_to_collected_flash_news(self):
        snapshot = {"news": [{"title": "白酒消费回暖", "summary": "", "url": "https://example.com/b"},
                             {"title": "无关新闻", "summary": "", "url": "https://example.com/c"}]}
        with patch.object(market, "search_topic_news", side_effect=market.SourceUnavailable("offline")), \
             patch.object(market, "get_hot_news", return_value=snapshot):
            result = market.topic_news("白酒")
        self.assertEqual([n["title"] for n in result["web_news"]], ["白酒消费回暖"])
        self.assertEqual((result["news_status"], result["news_primary_status"]), ("fallback", "unavailable"))


class SteadyFallbackTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()

    def test_sina_daily_bars_replace_missing_tencent_bars(self):
        first = date(2025, 12, 1)
        bars = [{"date": (first + timedelta(days=i)).isoformat(), "open": 10 + i * 0.01, "close": 10.2 + i * 0.01,
                 "high": 10.5 + i * 0.01, "low": 9.8 + i * 0.01, "volume": 1000} for i in range(130)]
        now = datetime(2026, 6, 1, 16, 0, tzinfo=market.CHINA_TZ)
        with patch.object(market, "fetch_tencent_bars", return_value=[]), \
             patch.object(market, "get_kline", return_value=bars) as sina, \
             patch.object(market, "fetch_qfq_factors", return_value=[("1900-01-01", 1.0)]):
            live, source = market.steady_live_bars(1, "600900", now)
        sina.assert_called_once_with(1, "600900", "daily", 128)
        self.assertEqual(len(live), 130)
        self.assertEqual(source, "新浪财经日线，按新浪复权因子等比前复权")


if __name__ == "__main__":
    unittest.main()
