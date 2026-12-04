import unittest
from unittest.mock import Mock, patch

import app as market


def json_response(payload):
    response = Mock()
    response.json.return_value = payload
    return response


SINA_ROW = {"symbol": "sh601398", "code": "601398", "name": "工商银行", "trade": "9.400",
            "changepercent": 3.297, "volume": 485906167, "amount": 4465683691,
            "mktcap": 335021881.66366, "turnoverratio": 0.18022}
OFFICIAL_LISTING = {"members": {"600000": "浦发银行"}, "source": "中证指数官方样本",
                    "source_url": "https://example.test/cons.xls", "sample_date": "2026-11-20", "incomplete": False}


class FastSourceTests(unittest.TestCase):
    def setUp(self):
        market._cache.clear()

    def test_sina_row_uses_the_same_units_as_eastmoney(self):
        stock = market.sina_stock({**SINA_ROW, "name": "京东方Ａ"})
        self.assertEqual(stock["price"], 9.4)
        self.assertEqual(stock["volume"], 4859062)  # shares -> lots of 100
        self.assertAlmostEqual(stock["market_cap"], 3350218816636.6, places=0)  # 10k yuan -> yuan
        self.assertEqual(stock["name"], "京东方A")  # full-width letters normalised
        self.assertIsNone(market.sina_stock({**SINA_ROW, "trade": "0.000"})["price"])

    def test_constituents_and_quotes_come_from_sina_when_it_answers(self):
        rows = [{**SINA_ROW, "code": f"60{i:04d}"} for i in range(50)]

        def fake_get(url, params=None, **kwargs):
            return json_response("300" if url.endswith("getHQNodeStockCountSimple") else rows), None

        with patch.object(market, "http_get", side_effect=fake_get), \
             patch.object(market, "get_index_members", return_value=OFFICIAL_LISTING), \
             patch.object(market, "batch_quotes") as eastmoney_quotes:
            result = market.get_index_constituents("sh000300", top_n=50)
        eastmoney_quotes.assert_not_called()  # quotes arrive with the Sina rows
        self.assertEqual(result["total"], 300)
        self.assertEqual(len(result["stocks"]), 50)
        self.assertFalse(result["incomplete"])
        self.assertEqual((result["source"], result["quote_source"]), ("新浪财经行情中心", "新浪财经"))

    def test_constituents_fall_back_to_official_files_when_sina_fails(self):
        with patch.object(market, "http_get", return_value=(None, "offline")), \
             patch.object(market, "get_index_members", return_value=OFFICIAL_LISTING), \
             patch.object(market, "batch_quotes", return_value={}):
            result = market.get_index_constituents("sh000300", top_n=50)
        self.assertEqual(result["source"], "中证指数官方样本")
        self.assertEqual([s["code"] for s in result["stocks"]], ["600000"])

    def test_short_sina_page_is_not_trusted(self):
        def fake_get(url, params=None, **kwargs):
            return json_response("300" if url.endswith("getHQNodeStockCountSimple") else [SINA_ROW]), None

        with patch.object(market, "http_get", side_effect=fake_get), \
             patch.object(market, "get_index_members", return_value=OFFICIAL_LISTING) as official, \
             patch.object(market, "batch_quotes", return_value={}):
            market.get_index_constituents("sh000300", top_n=50)
        official.assert_called_once()

    def test_index_without_sina_node_uses_official_files(self):
        with patch.object(market, "sina_node_rows") as sina, \
             patch.object(market, "get_index_members", return_value=OFFICIAL_LISTING), \
             patch.object(market, "batch_quotes", return_value={}):
            market.get_index_constituents("sh000852", top_n=50)
        sina.assert_not_called()

    def test_unknown_index_is_rejected_without_network(self):
        with patch.object(market, "http_get", side_effect=AssertionError("no network expected")):
            response = market.app.test_client().get("/api/index/sh999999/constituents")
        self.assertEqual(response.status_code, 400)

    def test_popular_stocks_fall_back_to_sina_when_eastmoney_list_fails(self):
        rows = [SINA_ROW, {**SINA_ROW, "code": "830799", "symbol": "bj830799"}]
        with patch.object(market, "em_list", return_value=([], 0)), \
             patch.object(market, "http_get", return_value=(json_response(rows), None)):
            stocks = market.get_popular_stocks(2)
        self.assertEqual([s["code"] for s in stocks], ["601398"])  # Beijing exchange code filtered out
        self.assertEqual(stocks[0]["volume"], 4859062)


if __name__ == "__main__":
    unittest.main()
