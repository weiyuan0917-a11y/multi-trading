import os
import unittest
from unittest.mock import patch

from api.services.account_routing import (
    MARKET_DATA_LONGBRIDGE,
    MARKET_DATA_PUBLIC,
    RESEARCH_LONGBRIDGE,
    resolve_account_routing,
)


class TestAccountRouting(unittest.TestCase):
    class _NoRegistry:
        def get_default_account_id(self, **_kwargs):
            raise ValueError("no registry")

        def get_account_record(self, *_args, **_kwargs):
            raise ValueError("no registry")

    def test_empty_configuration_preserves_default_behavior(self):
        with patch.dict(
            os.environ,
            {
                "DEFAULT_ACCOUNT_ID": "longbridge-main",
                "EXECUTION_ACCOUNT_ID": "",
                "MARKET_DATA_ACCOUNT_ID": "",
                "RESEARCH_DATA_SOURCE": "",
            },
            clear=False,
        ):
            route = resolve_account_routing("", registry=self._NoRegistry())

        self.assertEqual("longbridge-main", route.execution_account_id)
        self.assertEqual("execution", route.market_data_account)
        self.assertEqual("market_data", route.research_data_source)

    def test_longbridge_can_be_selected_as_read_only_data_source(self):
        with patch.dict(
            os.environ,
            {
                "DEFAULT_ACCOUNT_ID": "fosun-main",
                "EXECUTION_ACCOUNT_ID": "fosun-main",
                "MARKET_DATA_ACCOUNT_ID": "longbridge_global",
                "RESEARCH_DATA_SOURCE": "longbridge",
            },
            clear=False,
        ):
            route = resolve_account_routing("", registry=self._NoRegistry())

        self.assertEqual("fosun-main", route.execution_account_id)
        self.assertEqual(MARKET_DATA_LONGBRIDGE, route.market_data_account)
        self.assertEqual(RESEARCH_LONGBRIDGE, route.research_data_source)
        self.assertEqual("longbridge", route.market_data_broker_provider)

    def test_public_market_data_is_explicit(self):
        with patch.dict(
            os.environ,
            {
                "DEFAULT_ACCOUNT_ID": "fosun-main",
                "MARKET_DATA_ACCOUNT_ID": "public",
                "RESEARCH_DATA_SOURCE": "public",
            },
            clear=False,
        ):
            route = resolve_account_routing("", registry=self._NoRegistry())

        self.assertEqual(MARKET_DATA_PUBLIC, route.market_data_account)
        self.assertEqual("public", route.market_data_broker_provider)
        self.assertEqual("public", route.research_data_source)


if __name__ == "__main__":
    unittest.main()
