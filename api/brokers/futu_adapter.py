from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

from api.brokers.base import BrokerAdapter, BrokerContexts, BrokerCredentials, StockOrderRequest


@dataclass
class FutuContexts:
    quote_context: Any
    trade_context: Any
    host: str
    port: int
    trade_market: str
    trade_env: str
    acc_id: int | None
    security_firm: str
    unlock_password: str = ""
    _closed: bool = field(default=False, init=False, repr=False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for value in (self.quote_context, self.trade_context):
            fn = getattr(value, "close", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass


class FutuAdapter(BrokerAdapter):
    """Futu OpenD adapter.

    OpenD owns login/session state.  The project only stores connection and
    account selectors here; the optional unlock password is intentionally not
    accepted from the generic setup form.
    """

    broker_id = "futu"

    _CONNECT_ERROR_KEYS = (
        "futu",
        "opend",
        "connection",
        "connect",
        "timeout",
        "timed out",
        "refused",
        "socket",
        "not connected",
        "permission",
        "unauthorized",
        "ret_code",
        "retcode",
    )

    def create_contexts(self, credentials: BrokerCredentials) -> BrokerContexts:
        extras = dict(credentials.extras or {})
        host = str(extras.get("opend_host") or "127.0.0.1").strip() or "127.0.0.1"
        port = self._int(extras.get("opend_port"), 11111)
        encrypted = self._bool(extras.get("opend_encrypt"), False)
        market = str(extras.get("trade_market") or "US").strip().upper() or "US"
        env = str(extras.get("trade_env") or "SIMULATE").strip().upper() or "SIMULATE"
        security_firm = str(extras.get("security_firm") or "FUTUSECURITIES").strip().upper()
        acc_id = self._optional_int(extras.get("acc_id") or credentials.access_token)
        unlock_password = str(extras.get("unlock_password") or "").strip()

        rsa_file = str(extras.get("opend_rsa_file") or extras.get("rsa_file") or "").strip()
        try:
            from futu import OpenQuoteContext, OpenSecTradeContext
        except Exception as exc:
            raise RuntimeError("Futu SDK is not installed. Install futu-api before connecting a futu account.") from exc

        if encrypted:
            if not rsa_file:
                raise RuntimeError(
                    "Futu OpenD encryption is enabled, but no RSA private key file was configured "
                    "(set opend_rsa_file or disable OpenD encryption)."
                )
            try:
                from futu import SysConfig
            except Exception as exc:
                raise RuntimeError("Installed Futu SDK does not expose RSA configuration support.") from exc
            SysConfig.enable_proto_encrypt(True)
            SysConfig.set_init_rsa_file(rsa_file)

        quote = OpenQuoteContext(host=host, port=port, is_encrypt=encrypted)
        try:
            kwargs = {
                "filter_trdmarket": self._enum("TrdMarket", market, "NONE"),
                "host": host,
                "port": port,
                "security_firm": self._enum("SecurityFirm", security_firm, "FUTUSECURITIES"),
                "is_encrypt": encrypted,
            }
            try:
                trade = OpenSecTradeContext(**kwargs)
            except TypeError:
                kwargs.pop("is_encrypt", None)
                trade = OpenSecTradeContext(**kwargs)
        except Exception:
            self._close(quote)
            raise

        ctx = FutuContexts(
            quote_context=quote,
            trade_context=trade,
            host=host,
            port=port,
            trade_market=market,
            trade_env=env,
            acc_id=acc_id,
            security_firm=security_firm,
            unlock_password=unlock_password,
        )
        return BrokerContexts(quote=ctx, trade=ctx)

    def is_connect_error(self, err: Exception | str) -> bool:
        text = str(err or "").lower()
        return any(key.lower() in text for key in self._CONNECT_ERROR_KEYS)

    def get_quotes(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        ctx = self._ctx(quote_ctx)
        codes = [self._to_futu_symbol(s) for s in symbols if str(s or "").strip()]
        if not codes:
            return []
        self._subscribe(ctx.quote_context, codes, "QUOTE")
        ret, data = ctx.quote_context.get_stock_quote(codes)
        self._raise_ret(ret, data, "get_stock_quote")
        return [self._quote_row(row) for row in self._rows(data)]

    def get_static_info(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        ctx = self._ctx(quote_ctx)
        try:
            from futu import Market, SecurityType

            market = self._enum_value(Market, self._market_for_symbols(symbols), "US")
            sec_type = getattr(SecurityType, "STOCK", None)
            ret, data = ctx.quote_context.get_stock_basicinfo(market, sec_type)
            self._raise_ret(ret, data, "get_stock_basicinfo")
            wanted = {self._to_futu_symbol(s) for s in symbols}
            rows = [r for r in self._rows(data) if not wanted or str(self._get(r, "code", default="")) in wanted]
            return [SimpleNamespace(symbol=self._from_futu_symbol(self._get(r, "code", default="")), lot_size=1, raw=r) for r in rows]
        except (AttributeError, ImportError, NotImplementedError):
            return [SimpleNamespace(symbol=str(s).strip().upper(), lot_size=1, raw=None) for s in symbols]

    def get_account_balance(self, trade_ctx: Any) -> list[Any]:
        ctx = self._ctx(trade_ctx)
        kwargs = self._trade_selector(ctx)
        ret, data = ctx.trade_context.accinfo_query(**kwargs)
        self._raise_ret(ret, data, "accinfo_query")
        rows = self._rows(data)
        row = rows[0] if rows else data
        return [SimpleNamespace(
            net_assets=float(self._get(row, "total_assets", "net_assets", "equity", default=0) or 0),
            buy_power=float(self._get(row, "cash", "available_cash", "buy_power", default=0) or 0),
            currency=str(self._get(row, "currency", default="USD") or "USD"),
            raw=row,
        )]

    def get_stock_positions(self, trade_ctx: Any) -> Any:
        ctx = self._ctx(trade_ctx)
        ret, data = ctx.trade_context.position_list_query(**self._trade_selector(ctx))
        self._raise_ret(ret, data, "position_list_query")
        positions = [self._position_row(row) for row in self._rows(data)]
        return SimpleNamespace(channels=[SimpleNamespace(positions=positions)])

    def get_today_orders(self, trade_ctx: Any) -> list[Any]:
        ctx = self._ctx(trade_ctx)
        ret, data = ctx.trade_context.order_list_query(**self._trade_selector(ctx))
        self._raise_ret(ret, data, "order_list_query")
        return [self._order_row(row) for row in self._rows(data)]

    def submit_stock_order(self, trade_ctx: Any, request: StockOrderRequest) -> Any:
        ctx = self._ctx(trade_ctx)
        kwargs = self._trade_selector(ctx)
        kwargs.update(
            {
                "price": float(request.submitted_price or 0),
                "qty": int(request.submitted_quantity),
                "code": self._to_futu_symbol(request.symbol),
                "trd_side": self._enum("TrdSide", "BUY" if request.side == "buy" else "SELL", "BUY"),
                "order_type": self._order_type(request.order_type),
            }
        )
        if request.time_in_force:
            kwargs["time_in_force"] = self._enum("TimeInForce", request.time_in_force.upper(), "DAY")
        if request.order_type == "market":
            kwargs["price"] = 0
        self._unlock_if_needed(ctx)
        ret, data = ctx.trade_context.place_order(**kwargs)
        self._raise_ret(ret, data, "place_order")
        row = self._rows(data)
        raw = row[0] if row else data
        return SimpleNamespace(order_id=str(self._get(raw, "order_id", "orderId", default="") or ""), raw=raw)

    def cancel_order(self, trade_ctx: Any, order_id: str) -> None:
        ctx = self._ctx(trade_ctx)
        self._unlock_if_needed(ctx)
        from futu import ModifyOrderOp

        cancel_op = getattr(ModifyOrderOp, "CANCEL", None)
        if cancel_op is None:
            raise RuntimeError("Futu SDK does not expose ModifyOrderOp.CANCEL")
        kwargs = self._trade_selector(ctx)
        kwargs.update(
            {
                "order_id": str(order_id),
                "modify_order_op": cancel_op,
                "qty": 0,
                "price": 0,
            }
        )
        ret, data = ctx.trade_context.modify_order(**kwargs)
        self._raise_ret(ret, data, "modify_order")

    def get_order_detail(self, trade_ctx: Any, order_id: str) -> Any:
        ctx = self._ctx(trade_ctx)
        ret, data = ctx.trade_context.order_list_query(order_id=str(order_id), **self._trade_selector(ctx))
        self._raise_ret(ret, data, "order_list_query")
        rows = self._rows(data)
        return self._order_row(rows[0]) if rows else None

    def get_history_candlesticks_by_date(self, quote_ctx: Any, *, symbol: str, period: Any, adjust_type: Any, start: Any, end: Any, trade_sessions: Any) -> list[Any]:
        ctx = self._ctx(quote_ctx)
        ktype = self._kline_type(period)
        autype = self._enum("AuType", "QFQ", "QFQ")
        session = self._enum("Session", "ALL", "ALL")
        ret, data, page_key = ctx.quote_context.request_history_kline(
            self._to_futu_symbol(symbol),
            start=self._date_text(start),
            end=self._date_text(end),
            ktype=ktype,
            autype=autype,
            max_count=1000,
            session=session,
        )
        self._raise_ret(ret, data, "request_history_kline")
        return [self._bar_row(row) for row in self._rows(data)]

    def get_option_chain_expiry_dates(self, quote_ctx: Any, symbol: str) -> list[Any]:
        raise NotImplementedError("Futu option chain mapping is not implemented yet")

    def get_option_chain_by_date(self, quote_ctx: Any, symbol: str, expiry_date: Any) -> list[Any]:
        raise NotImplementedError("Futu option chain mapping is not implemented yet")

    def get_depth(self, quote_ctx: Any, symbol: str) -> Any:
        ctx = self._ctx(quote_ctx)
        code = self._to_futu_symbol(symbol)
        self._subscribe(ctx.quote_context, [code], "ORDER_BOOK")
        ret, data = ctx.quote_context.get_order_book(code)
        self._raise_ret(ret, data, "get_order_book")
        return data

    def get_option_quotes(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        raise NotImplementedError("Futu option quote mapping is not implemented yet")

    def get_calc_indexes(self, quote_ctx: Any, symbols: list[str], indexes: list[Any]) -> list[Any]:
        raise NotImplementedError("Futu calculated indexes are not implemented yet")

    def get_intraday(self, quote_ctx: Any, symbol: str) -> list[Any]:
        ctx = self._ctx(quote_ctx)
        code = self._to_futu_symbol(symbol)
        self._subscribe(ctx.quote_context, [code], "TICKER")
        ret, data = ctx.quote_context.get_rt_data(code)
        self._raise_ret(ret, data, "get_rt_data")
        return self._rows(data)

    def get_watchlist(self, quote_ctx: Any) -> list[Any]:
        raise NotImplementedError("Futu watchlist is not implemented yet")

    @staticmethod
    def _ctx(value: Any) -> FutuContexts:
        if isinstance(value, FutuContexts):
            return value
        raise TypeError("Futu context is not a FutuContexts instance")

    @staticmethod
    def _close(value: Any) -> None:
        fn = getattr(value, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    @staticmethod
    def _int(value: Any, default: int) -> int:
        try:
            return int(value)
        except Exception:
            return default

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        try:
            n = int(value)
            return n if n > 0 else None
        except Exception:
            return None

    @staticmethod
    def _bool(value: Any, default: bool) -> bool:
        if value is None or value == "":
            return default
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _get(row: Any, *names: str, default: Any = None) -> Any:
        for name in names:
            if isinstance(row, dict) and name in row:
                return row.get(name)
            if hasattr(row, name):
                return getattr(row, name)
        return default

    @staticmethod
    def _rows(data: Any) -> list[Any]:
        if data is None:
            return []
        if hasattr(data, "to_dict"):
            try:
                return list(data.to_dict("records"))
            except Exception:
                pass
        if isinstance(data, list):
            return data
        if isinstance(data, tuple):
            return list(data)
        return [data]

    @staticmethod
    def _raise_ret(ret: Any, data: Any, method: str) -> None:
        try:
            from futu import RET_OK

            ok = ret == RET_OK
        except Exception:
            ok = str(ret).upper() in {"0", "RET_OK", "OK"}
        if not ok:
            raise RuntimeError(f"futu_{method}_failed: {data}")

    @staticmethod
    def _enum_value(cls: Any, value: str, default: str) -> Any:
        return getattr(cls, str(value or default).strip().upper(), getattr(cls, default, value))

    @classmethod
    def _enum(cls, name: str, value: str, default: str) -> Any:
        try:
            import futu

            return cls._enum_value(getattr(futu, name), value, default)
        except Exception:
            return value

    @classmethod
    def _order_type(cls, value: str) -> Any:
        return cls._enum("OrderType", "NORMAL" if value == "limit" else "MARKET", "NORMAL")

    @classmethod
    def _kline_type(cls, value: Any) -> Any:
        text = str(getattr(value, "name", value) or "").lower()
        mapping = {"1m": "K_1M", "5m": "K_5M", "10m": "K_10M", "15m": "K_15M", "30m": "K_30M", "1h": "K_60M", "2h": "K_120M", "4h": "K_240M", "1d": "K_DAY", "day": "K_DAY"}
        for key, enum_name in mapping.items():
            if key in text:
                return cls._enum("KLType", enum_name, "K_DAY")
        return cls._enum("KLType", "K_DAY", "K_DAY")

    @staticmethod
    def _date_text(value: Any) -> str:
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        return str(value or "")[:10]

    @classmethod
    def _to_futu_symbol(cls, symbol: str) -> str:
        text = str(symbol or "").strip().upper()
        if "." not in text:
            return text
        code, market = text.rsplit(".", 1)
        return f"{market}.{code}"

    @classmethod
    def _from_futu_symbol(cls, symbol: Any) -> str:
        text = str(symbol or "").strip().upper()
        if "." not in text:
            return text
        market, code = text.split(".", 1)
        return f"{code}.{market}"

    @classmethod
    def _market_for_symbols(cls, symbols: list[str]) -> str:
        first = str(symbols[0] if symbols else "").upper()
        return first.rsplit(".", 1)[-1] if "." in first else "US"

    @classmethod
    def _subscribe(cls, quote: Any, codes: list[str], subtype: str) -> None:
        sub = cls._enum("SubType", subtype, subtype)
        ret, data = quote.subscribe(codes, [sub], subscribe_push=False)
        cls._raise_ret(ret, data, "subscribe")

    @classmethod
    def _trade_selector(cls, ctx: FutuContexts) -> dict[str, Any]:
        out = {
            "trd_env": cls._enum("TrdEnv", ctx.trade_env, "SIMULATE"),
            "acc_id": int(ctx.acc_id or 0),
        }
        return out

    @classmethod
    def _unlock_if_needed(cls, ctx: FutuContexts) -> None:
        if ctx.trade_env != "REAL" or not ctx.unlock_password:
            return
        ret, data = ctx.trade_context.unlock_trade(ctx.unlock_password)
        cls._raise_ret(ret, data, "unlock_trade")

    @classmethod
    def _quote_row(cls, row: Any) -> Any:
        return SimpleNamespace(
            symbol=cls._from_futu_symbol(cls._get(row, "code", "symbol", default="")),
            last_done=float(cls._get(row, "last_price", "last_done", default=0) or 0),
            prev_close=float(cls._get(row, "prev_close_price", "prev_close", default=0) or 0),
            timestamp=cls._get(row, "data_time", "timestamp", default=None),
            raw=row,
        )

    @classmethod
    def _position_row(cls, row: Any) -> Any:
        return SimpleNamespace(
            symbol=cls._from_futu_symbol(cls._get(row, "code", "symbol", default="")),
            quantity=float(cls._get(row, "qty", "quantity", "position", default=0) or 0),
            cost_price=float(cls._get(row, "cost_price", "average_cost", default=0) or 0),
            raw=row,
        )

    @classmethod
    def _order_row(cls, row: Any) -> Any:
        return SimpleNamespace(
            order_id=str(cls._get(row, "order_id", "orderId", default="") or ""),
            symbol=cls._from_futu_symbol(cls._get(row, "code", "symbol", default="")),
            side=str(cls._get(row, "trd_side", "side", default="") or ""),
            quantity=float(cls._get(row, "qty", "quantity", default=0) or 0),
            price=cls._get(row, "price", "order_price", default=None),
            status=str(cls._get(row, "order_status", "status", default="") or ""),
            raw=row,
        )

    @classmethod
    def _bar_row(cls, row: Any) -> Any:
        return SimpleNamespace(
            timestamp=cls._get(row, "time_key", "timestamp", "date", default=None),
            open=float(cls._get(row, "open", default=0) or 0),
            high=float(cls._get(row, "high", default=0) or 0),
            low=float(cls._get(row, "low", default=0) or 0),
            close=float(cls._get(row, "close", default=0) or 0),
            volume=float(cls._get(row, "volume", default=0) or 0),
            raw=row,
        )
