import os
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from io import BytesIO
from datetime import datetime
from pathlib import Path
from unittest.mock import patch, Mock

import app as market


class MarketTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()
        market._commentary_cache.clear()
        market._source_health.clear()

    def test_float_eastmoney_percent_not_rescaled(self):
        response = Mock()
        response.json.return_value = {'data': {'diff': [{
            'f12': '000001', 'f14': '测试公司', 'f2': 12.3,
            'f3': 5.67, 'f7': 2.5, 'f5': 10000,
        }]}}
        with patch.object(market, 'http_get', return_value=(response, None)):
            stock = market.get_popular_stocks(1)[0]
        self.assertEqual(stock['price'], 12.3)
        self.assertEqual(stock['change_pct'], 5.67)
        self.assertEqual(stock['turnover'], 2.5)

    def test_search_without_local_list_asks_sina_only(self):
        # 东方财富搜索已失效，本地名单不存在时只问新浪一次
        fallback = Mock(text='var suggestvalue="贵州茅台,11,600519,sh600519,贵州茅台,,;";')
        with patch.object(market, 'LOCAL_STOCK_LIST', Path('/nonexistent/stocks.csv')), \
             patch.object(market, 'http_get', return_value=(fallback, None)) as upstream:
            result = market.search_stocks('茅台')
        self.assertEqual(result[0]['code'], '600519')
        self.assertEqual(result[0]['name'], '贵州茅台')
        self.assertEqual(upstream.call_count, 1)
        self.assertIn('sinajs', upstream.call_args.args[0])

    def test_topics_are_derived_and_ranked_from_fetched_boards(self):
        boards = [dict(name='测试板块甲', code='BK1001', change_pct=1.2, amount=1e9, source='东方财富', kind='board'),
                  dict(name='测试板块乙', code='BK1002', change_pct=6.2, amount=1e9, source='东方财富', kind='board')]
        snapshot = market.build_hot_snapshot(boards, [])
        self.assertEqual(snapshot['hot_topics'], ['测试板块乙', '测试板块甲'])
        self.assertEqual(snapshot['status'], 'partial')
        self.assertNotIn('人工智能', snapshot['hot_topics'])

    def test_ranked_hot_topics_survive_missing_quote_fields(self):
        text = 'var S_Finance_bankuai_class = {"gn_bjgn":"gn_bjgn,白酒概念,20,,,,,,sh600519,,,,"};'
        with patch.object(market, "http_get", return_value=(Mock(text=text), None)):
            boards = market.fetch_trending_boards()
        topic = market.build_hot_snapshot(boards, [])["topics"][0]
        self.assertEqual((topic["name"], topic["code"], topic["source"]), ("白酒概念", "gn_bjgn", "新浪财经"))
        self.assertIsNone(topic["change_pct"])
        self.assertIsNone(topic["amount"])

    def test_total_source_failure_keeps_last_success(self):
        old = {'topics': [{'name': '历史板块'}], 'hot_topics': ['历史板块'], 'news': [],
               'updated_at': '2026-11-04T15:00:00+08:00', 'fetched_at': 1}
        with patch.object(market, '_hot_snapshot', old), \
             patch.object(market, 'fetch_trending_boards', return_value=[]), \
             patch.object(market, 'fetch_market_news', return_value=[]):
            market.refresh_hot_news()
            self.assertEqual(market._hot_snapshot, old)
            self.assertFalse(market._hot_refreshing.is_set())

    def test_partial_failure_retains_topic_timestamp(self):
        old = {'topics': [{'name': '历史板块'}], 'hot_topics': ['历史板块'], 'news': [],
               'updated_at': '2026-11-04T15:00:00+08:00', 'fetched_at': 1}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(market, 'HOT_NEWS_FILE', Path(directory) / 'cache.json'), \
             patch.object(market, '_hot_snapshot', old), \
             patch.object(market, 'fetch_trending_boards', return_value=[]), \
             patch.object(market, 'fetch_market_news', return_value=[{'title': '新资讯', 'url': 'https://example.com'}]):
            market.refresh_hot_news()
            self.assertTrue(market._hot_snapshot['topics_stale'])
            self.assertEqual(market._hot_snapshot['topics_updated_at'], old['updated_at'])
            self.assertEqual(market._hot_snapshot['news'][0]['title'], '新资讯')

    def test_startup_loads_saved_topics_before_partial_refresh(self):
        saved = {"topics": [{"name": "历史板块"}], "hot_topics": ["历史板块"], "news": [],
                 "updated_at": "2026-11-04T15:00:00+08:00", "fetched_at": 1}
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "cache.json"
            file.write_text(json.dumps(saved), encoding="utf-8")
            with patch.object(market, "HOT_NEWS_FILE", file), \
                 patch.object(market, "_hot_snapshot", None), \
                 patch.object(market, "fetch_trending_boards", return_value=[]), \
                 patch.object(market, "fetch_market_news", return_value=[{"title": "新资讯"}]):
                market.refresh_hot_news()
                self.assertEqual(market._hot_snapshot["hot_topics"], ["历史板块"])
                self.assertTrue(market._hot_snapshot["topics_stale"])

    def test_reading_uses_matching_dates_and_distinguishes_rules(self):
        info = dict(name='测试股票', price=12, change_pct=2, high=12.4, low=11.8,
                    quote_time='2026-11-03 15:00:00')
        bars = [dict(close=10, volume=100, date=f'2026-10-{day:02d}') for day in range(1, 26)]
        bars.append(dict(close=999, volume=99999, date='2026-11-04'))
        reading = market.make_stock_reading(info, bars)
        self.assertEqual(reading['mode'], 'rules')
        self.assertIn('MA5 10.00 / MA20 10.00', str(reading['points']))
        self.assertIn('尚未接入 AI', reading['notice'])
        self.assertNotIn('999', reading['summary'])

    def test_missing_quotes_do_not_produce_analysis(self):
        result = market.make_stock_reading({'price': 0}, [])
        self.assertEqual(result['mode'], 'unavailable')
        self.assertFalse(result['points'])

    def test_commentary_does_not_call_model_without_configuration(self):
        info = dict(name='测试', price=10, change_pct=0, quote_time='2026-11-05 15:00:00')
        with patch.dict(os.environ, {'STOCK_AI_API_KEY':'', 'STOCK_AI_MODEL':''}), \
             patch.object(market, 'get_stock_info', return_value=info), \
             patch.object(market, 'get_kline', return_value=[]), \
             patch.object(market.requests, 'post') as post:
            response = market.app.test_client().get('/api/stock/000001/commentary')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['mode'], 'rules')
        post.assert_not_called()

    def test_ai_failure_returns_labeled_reading(self):
        info = dict(name='测试', price=10, change_pct=0, quote_time='2026-11-05 15:00:00')
        with patch.dict(os.environ, {'STOCK_AI_API_KEY':'test-only', 'STOCK_AI_MODEL':'test-model'}), \
             patch.object(market, 'get_stock_info', return_value=info), \
             patch.object(market, 'get_kline', return_value=[]), \
             patch.object(market.requests, 'post', side_effect=RuntimeError('unavailable')):
            response = market.app.test_client().get('/api/stock/000001/commentary')
        self.assertEqual(response.json['mode'], 'rules')
        self.assertIn('AI 服务暂不可用', response.json['notice'])

    def test_invalid_stock_code_is_rejected(self):
        response = market.app.test_client().get('/api/stock/not-a-stock/commentary')
        self.assertEqual(response.status_code, 400)


    def test_catalogue_merges_sina_concepts_and_industries(self):
        concept = 'var S_Finance_bankuai_class = {"gn_bjgn":"gn_bjgn,白酒概念,20,1,0,1.5,1,2,sh600519,1,1,1,贵州茅台"};'
        industry = 'var S_Finance_bankuai_sinaindustry = {"new_mthy":"new_mthy,煤炭行业,30,1,0,-0.5,1,2,sh601088,1,1,1,中国神华"};'
        with patch.object(market, "http_get", side_effect=lambda url, **kwargs:
                          (Mock(text=concept if "newFLJK" in url else industry), None)) as upstream:
            self.assertEqual(market.search_concepts("白酒")[0], {"code": "gn_bjgn", "name": "白酒概念", "score": 1.0})
            self.assertEqual(market.search_concepts("煤炭")[0]["code"], "new_mthy")  # 「行业」后缀也去掉再比较
            self.assertEqual(len(market.get_all_concepts()), 2)
        self.assertEqual(upstream.call_count, 2)  # 两份目录都取到了，之后用缓存

    def test_incomplete_catalogue_is_not_cached(self):
        concept = 'var S_Finance_bankuai_class = {"gn_bjgn":"gn_bjgn,白酒概念,20,1,0,1.5,1,2,sh600519,1,1,1,贵州茅台"};'
        with patch.object(market, "http_get", side_effect=lambda url, **kwargs:
                          (Mock(text=concept), None) if "newFLJK" in url else (None, "offline")):
            self.assertEqual(market.get_all_concepts(), [{"code": "gn_bjgn", "name": "白酒概念"}])
            self.assertIsNone(market._cache_get("concepts:all"))
            with self.assertRaises(market.SourceUnavailable):  # 目录不全时找不到，不能说成「没有这个话题」
                market.search_concepts("煤炭")

    def test_match_filters_ineligible_securities_and_batches_only_displayed_rows(self):
        stocks = [{"code": "399997", "name": "指数"}, {"code": "161725", "name": "基金"}]
        stocks += [{"code": f"600{i:03d}", "name": f"股票{i}"} for i in range(32)]
        with patch.object(market, "search_concepts", return_value=[]), \
             patch.object(market, "search_stocks", return_value=stocks), \
             patch.object(market, "batch_quotes", return_value={}) as batch:
            result = market.match_query_to_stocks("白酒")
        self.assertEqual(result["total_related"], 32)
        self.assertEqual(len(result["stocks"]), 20)
        self.assertEqual(len(batch.call_args.args[0]), 20)

    def test_html_kline_failure_is_not_cached_and_volume_is_in_lots(self):
        bad = Mock()
        bad.json.side_effect = ValueError("HTML")
        good = Mock()
        good.json.return_value = [{"day": "2026-11-05", "open": 1446.7, "close": 1452,
                                  "high": 1466, "low": 1430, "volume": 4671220}]
        with patch.object(market, "http_get", side_effect=[(bad, None), (good, None)]) as upstream:
            self.assertEqual(market.get_kline(1, "600519"), [])
            self.assertEqual(market.get_kline(1, "600519")[0]["volume"], 46712)
            self.assertEqual(upstream.call_count, 2)

    def test_trends_preserve_lots_and_only_latest_session(self):
        # 腾讯分时取不到时才用东方财富分时
        response = Mock()
        response.json.return_value = {"data": {"preClose": 10, "trends": [
            "2026-11-04 15:00,10,10,10,10,13,13000,10.01",
            "2026-11-05 09:31,10,10.5,10.5,10,20,20700,10.35",
        ]}}
        with patch.object(market, "http_get", side_effect=lambda url, **kwargs:
                          (None, "offline") if "gtimg" in url else (response, None)) as upstream:
            data = market.get_intraday(1, "600519")
        self.assertEqual(upstream.call_count, 2)
        self.assertEqual(data["source"], "东方财富分时")
        self.assertEqual(data["trade_date"], "2026-11-05")
        self.assertEqual(data["minutes"][0]["volume"], 20)
        self.assertEqual(data["minutes"][0]["avg_price"], 10.35)

    def test_cni_sample_uses_latest_date_and_retains_leading_zeroes(self):
        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        sheet.append(["日期", "样本代码", "样本简称"])
        sheet.append(["2026-10-30", 2, "旧样本"])
        sheet.append(["2026-11-05", 1, "新样本"])
        buffer = BytesIO()
        book.save(buffer)
        self.assertEqual(market.parse_cni_samples(buffer.getvalue()), ({"000001": "新样本"}, "2026-11-05"))

    def test_topic_news_does_not_cache_failure(self):
        today = datetime.now(market.CHINA_TZ).strftime("%a, %d %b %Y 08:00:00 GMT")
        rss = ('<rss><channel><item><title>白酒板块走强 - 测试财经</title><link>https://example.com/article</link>'
               f'<pubDate>{today}</pubDate><source>测试财经</source></item></channel></rss>').encode()
        with patch.object(market, "http_get", side_effect=[(None, "offline"), (Mock(content=rss), None)]) as upstream:
            with self.assertRaises(market.SourceUnavailable):
                market.search_topic_news("白酒")
            news = market.search_topic_news("白酒")
        self.assertEqual((news[0]["title"], news[0]["source"]), ("白酒板块走强", "测试财经"))
        self.assertIn("news.google.com", upstream.call_args.args[0])

    def test_flat_rsi_and_invalid_route_parameters(self):
        self.assertEqual(market.calc_rsi([12] * 20)[-1], 50)
        with market.app.test_client() as client:
            self.assertEqual(client.get("/api/stock/600519/chart?period=invalid").status_code, 400)
            self.assertEqual(client.get("/api/index/BK0896/constituents").status_code, 400)

    def test_commentary_merges_inflight_generation(self):
        started, release = Event(), Event()
        def generate(*args):
            started.set()
            if not release.wait(2):
                raise TimeoutError
            return {"mode": "ai", "summary": "测试"}
        with patch.object(market, "_generate_stock_commentary", side_effect=generate) as provider, \
             ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(market.get_stock_commentary, 1, "600519")
            self.assertTrue(started.wait(1))
            second = pool.submit(market.get_stock_commentary, 1, "600519")
            release.set()
            self.assertEqual(first.result()["summary"], second.result()["summary"])
            self.assertEqual(provider.call_count, 1)

    def test_eastmoney_fallback_keeps_quote_range_fields(self):
        # 新浪失败时只剩东方财富；之前漏请求了开盘/最高/最低/昨收/振幅，个股速读会因 None 比较报错
        stamp = datetime(2026, 11, 9, 15, 0, tzinfo=market.CHINA_TZ).timestamp()
        full = {'f57': '600519', 'f58': '贵州茅台', 'f43': 1440.06, 'f44': 1449.99, 'f45': 1435.08,
                'f46': 1442.0, 'f60': 1438.0, 'f169': 2.06, 'f170': 0.14, 'f171': 1.04, 'f124': stamp}

        def fake_get(url, params=None, headers=None, timeout=8):
            if 'sinajs' in url or 'gtimg' in url:  # 新浪和腾讯都取不到
                return None, 'offline'
            response = Mock()
            response.json.return_value = {'rc': 0, 'data': {f: full[f] for f in params['fields'].split(',') if f in full}}
            return response, None

        with patch.object(market, 'http_get', side_effect=fake_get):
            info = market.get_stock_info(1, '600519')
        self.assertEqual((info['open'], info['high'], info['low'], info['preclose']), (1442.0, 1449.99, 1435.08, 1438.0))
        self.assertEqual(info['quote_time'], '2026-11-09 15:00:00')
        reading = market.make_stock_reading(info, [])
        self.assertIn('当日区间', [point['label'] for point in reading['points']])

    def test_reading_tolerates_missing_fields(self):
        info = dict(name='测试', price=10.0, change_pct=None, high=None, low=None, amplitude=None, quote_time='')
        self.assertEqual(market.make_stock_reading(info, [])['mode'], 'rules')

    def test_http_get_retries_dropped_connection_but_not_timeout(self):
        ok = Mock()
        with patch.object(market._PROXIED, 'get', side_effect=[market.requests.ConnectionError('dropped'), ok]) as get, \
             patch.object(market.time, 'sleep'):
            self.assertIs(market.http_get('https://example.com')[0], ok)
        self.assertEqual(get.call_count, 2)
        with patch.object(market._PROXIED, 'get', side_effect=market.requests.Timeout('slow')) as get:
            self.assertIsNone(market.http_get('https://example.com')[0])
        self.assertEqual(get.call_count, 1)


if __name__ == '__main__':
    unittest.main()
