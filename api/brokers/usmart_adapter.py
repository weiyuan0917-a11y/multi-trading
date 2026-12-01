from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import requests
from Crypto.Cipher import PKCS1_v1_5
from Crypto.Hash import MD5
from Crypto.PublicKey import RSA
from Crypto.Signature.pkcs1_15 import PKCS115_SigScheme

from api.brokers.base import BrokerAdapter, BrokerContexts, BrokerCredentials, StockOrderRequest


@dataclass(frozen=True)
class USmartContexts:
    client: "USmartClient"


class USmartCrypto:
    def __init__(self, *, server_public_key: str, client_private_key: str):
        self.server_public_key = self._pem(server_public_key, "PUBLIC KEY")
        self.client_private_key = self._pem(client_private_key, "PRIVATE KEY")

    @staticmethod
    def _pem(value: str, label: str) -> bytes:
        raw = str(value or "").strip()
        if not raw:
            raise ValueError(f"missing_usmart_{label.lower().replace(' ', '_')}")
        if "BEGIN " in raw:
            return raw.encode("utf-8")
        return f"-----BEGIN {label}-----\n{raw}\n-----END {label}-----".encode("utf-8")

    def rsa_encrypt(self, value: Any) -> str:
        key = RSA.import_key(self.server_public_key)
        cipher = PKCS1_v1_5.new(key)
        encrypted = cipher.encrypt(str(value or "").encode("utf-8"))
        return base64.urlsafe_b64encode(encrypted).decode("utf-8")

    def sign_b64(self, content: str, *, urlsafe: bool = False) -> str:
        key = RSA.import_key(self.client_private_key)
        signer = PKCS115_SigScheme(key)
        digest = MD5.new(str(content or "").encode("utf-8"))
        raw = signer.sign(digest)
        encoder = base64.urlsafe_b64encode if urlsafe else base64.b64encode
        return encoder(raw).decode("utf-8")


class USmartClient:
    def __init__(
        self,
        *,
        trade_host: str,
        quote_host: str,
        x_lang: str,
        x_channel: str,
        area_code: str,
        phone_number: str,
        login_password: str,
        trade_password: str,
        server_public_key: str,
        client_private_key: str,
        timeout_seconds: float = 8.0,
    ):
        self.trade_host = str(trade_host or "").rstrip("/")
        self.quote_host = str(quote_host or "").rstrip("/")
        self.x_lang = str(x_lang or "1").strip() or "1"
        self.x_channel = str(x_channel or "").strip()
        self.area_code = str(area_code or "").strip()
        self.phone_number = str(phone_number or "").strip()
        self.login_password = str(login_password or "")
        self.trade_password = str(trade_password or "")
        self.timeout_seconds = float(timeout_seconds or 8.0)
        self.token = ""
        self.crypto = USmartCrypto(server_public_key=server_public_key, client_private_key=client_private_key)

    def login(self) -> str:
        data = self._post_trade(
            "/user-server/open-api/login",
            {
                "phoneNumber": self.crypto.rsa_encrypt(self.phone_number),
                "password": self.crypto.rsa_encrypt(self.login_password),
                "areaCode": self.area_code,
            },
            require_token=False,
        )
        token = self._get(data, "data", default={})
        if isinstance(token, dict):
            token = token.get("token")
        self.token = str(token or "").strip()
        if not self.token:
            raise RuntimeError(f"usmart_login_no_token: {data}")
        return self.token

    def trade_login(self) -> Any:
        return self._post_trade(
            "/user-server/open-api/trade-login",
            {"password": self.crypto.rsa_encrypt(self.trade_password)},
        )

    def stock_holding(self, exchange_type: str = "") -> Any:
        return self._post_trade("/stock-order-server/open-api/stock-holding", {"exchangeType": exchange_type})

    def today_entrust(self, exchange_type: str = "", page_num: int = 0, page_size: int = 100, stock_code: str = "") -> Any:
        return self._post_trade(
            "/stock-order-server/open-api/today-entrust",
            {
                "exchangeType": exchange_type,
                "pageNum": str(page_num),
                "pageSize": str(page_size),
                "stockCode": stock_code,
            },
        )

    def entrust_order(
        self,
        *,
        entrust_amount: int,
        entrust_price: Any,
        entrust_prop: str,
        entrust_type: str,
        exchange_type: str,
        stock_code: str,
        force_entrust_flag: bool = True,
    ) -> Any:
        return self._post_trade(
            "/stock-order-server/open-api/entrust-order",
            {
                "serialNo": self._serial_no(),
                "entrustAmount": str(int(entrust_amount)),
                "entrustPrice": str(entrust_price if entrust_price is not None else "0"),
                "entrustProp": entrust_prop,
                "entrustType": entrust_type,
                "exchangeType": exchange_type,
                "stockCode": stock_code,
                "password": self.crypto.rsa_encrypt(self.trade_password),
                "forceEntrustFlag": bool(force_entrust_flag),
            },
        )

    def modify_order(self, *, action_type: str, entrust_id: str, entrust_amount: int = 0, entrust_price: Any = 0) -> Any:
        return self._post_trade(
            "/stock-order-server/open-api/modify-order",
            {
                "actionType": action_type,
                "entrustAmount": str(int(entrust_amount or 0)),
                "entrustId": str(entrust_id or ""),
                "entrustPrice": str(entrust_price or 0),
                "forceEntrustFlag": True,
                "password": self.crypto.rsa_encrypt(self.trade_password),
            },
            headers={"X-Request-Id": self._unix_time(16)},
        )

    def realtime(self, secu_ids: list[str]) -> Any:
        return self._post_quote("/quotes-openservice/api/v1/realtime", {"secuIds": secu_ids})

    def basicinfo(self, market: str) -> Any:
        return self._post_quote("/quotes-openservice/api/v1/basicinfo", {"market": market})

    def orderbook(self, secu_id: str) -> Any:
        return self._post_quote("/quotes-openservice/api/v1/orderbook", {"secuId": secu_id})

    def timeline(self, secu_id: str, type_: int = 0) -> Any:
        return self._post_quote("/quotes-openservice/api/v1/timeline", {"secuId": secu_id, "type": type_})

    def _post_trade(self, api: str, params: dict[str, Any], *, require_token: bool = True, headers: dict[str, str] | None = None) -> Any:
        if require_token:
            self._ensure_login()
        body = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        req_headers = {
            "Content-type": "application/json; charset=utf-8",
            "X-Lang": self.x_lang,
            "X-Channel": self.x_channel,
            "X-Sign": self.crypto.sign_b64(body),
            "Authorization": self.token,
        }
        if headers:
            req_headers.update(headers)
        return self._post_json(f"{self.trade_host}{api}", body, req_headers)

    def _post_quote(self, api: str, params: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
        self._ensure_login()
        body = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        req_headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": self.token,
            "X-Channel": self.x_channel,
            "X-Lang": self.x_lang,
            "X-Request-Id": self._serial_no(),
            "X-Time": self._unix_time(10),
        }
        if headers:
            req_headers.update(headers)
        raw_content = "".join(
            [
                req_headers["Authorization"],
                req_headers["X-Channel"],
                req_headers["X-Lang"],
                req_headers["X-Request-Id"],
                req_headers["X-Time"],
                body,
            ]
        )
        req_headers["X-Sign"] = self.crypto.sign_b64(raw_content, urlsafe=True)
        return self._post_json(f"{self.quote_host}{api}", body, req_headers)

    def _post_json(self, url: str, body: str, headers: dict[str, str]) -> Any:
        resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=self.timeout_seconds)
        try:
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(f"usmart_invalid_response: http={resp.status_code} text={resp.text[:500]}") from exc
        if resp.status_code >= 400:
            raise RuntimeError(f"usmart_http_error: http={resp.status_code} body={data}")
        code = self._get(data, "code", default=0)
        if str(code) not in {"0", "200", ""} and code not in (0, None):
            raise RuntimeError(f"usmart_api_error: {data}")
        return data

    def _ensure_login(self) -> None:
        if not self.token:
            self.login()

    @staticmethod
    def _serial_no() -> str:
        return f"{int(time.time() * 1_000_000)}{int(time.time_ns() % 1000):03d}"

    @staticmethod
    def _unix_time(length: int = 10) -> str:
        return str(int(time.time() * (10 ** max(0, length - 10))))

    @staticmethod
    def _get(row: Any, *names: str, default: Any = None) -> Any:
        cur = row
        for name in names:
            if isinstance(cur, dict):
                cur = cur.get(name, default)
            else:
                cur = getattr(cur, name, default)
        return cur


class USmartAdapter(BrokerAdapter):
    broker_id = "usmart"

    _CONNECT_ERROR_KEYS = (
        "usmart",
        "open-api",
        "uSMART",
        "yxzq",
        "authorization",
        "signature",
        "encrypt",
        "decrypt",
        "login",
        "timeout",
        "connection",
        "network",
        "forbidden",
        "unauthorized",
    )

    def create_contexts(self, credentials: BrokerCredentials) -> BrokerContexts:
        extras = dict(credentials.extras or {})
        trade_host = str(extras.get("trade_host") or "").strip()
        quote_host = str(extras.get("quote_host") or "").strip()
        x_channel = str(extras.get("x_channel") or credentials.app_key or "").strip()
        phone_number = str(extras.get("phone_number") or credentials.access_token or "").strip()
        login_password = str(extras.get("login_password") or credentials.app_secret or "").strip()
        trade_password = str(extras.get("trade_password") or "").strip()
        server_public_key = str(extras.get("server_public_key") or "").strip()
        client_private_key = str(extras.get("client_private_key") or "").strip()
        missing = [
            name
            for name, value in {
                "trade_host": trade_host,
                "quote_host": quote_host,
                "x_channel": x_channel,
                "phone_number": phone_number,
                "login_password": login_password,
                "trade_password": trade_password,
                "server_public_key": server_public_key,
                "client_private_key": client_private_key,
            }.items()
            if not value
        ]
        if missing:
            raise ValueError(f"missing_usmart_credentials: {','.join(missing)}")
        client = USmartClient(
            trade_host=trade_host,
            quote_host=quote_host,
            x_lang=str(extras.get("x_lang") or "1"),
            x_channel=x_channel,
            area_code=str(extras.get("area_code") or "86"),
            phone_number=phone_number,
            login_password=login_password,
            trade_password=trade_password,
            server_public_key=server_public_key,
            client_private_key=client_private_key,
            timeout_seconds=float(extras.get("timeout_seconds") or 8.0),
        )
        client.login()
        client.trade_login()
        ctx = USmartContexts(client=client)
        return BrokerContexts(quote=ctx, trade=ctx)

    def is_connect_error(self, err: Exception | str) -> bool:
        text = str(err or "").lower()
        return any(key.lower() in text for key in self._CONNECT_ERROR_KEYS)

    def get_quotes(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        client = self._client(quote_ctx)
        ids = [self._to_secu_id(x) for x in symbols]
        data = self._data(client.realtime(ids))
        rows = self._extract_rows(data)
        by_id = {str(self._get(row, "secuId", "secuID", "id", default="")).lower(): row for row in rows}
        out: list[Any] = []
        for original, secu_id in zip(symbols, ids):
            row = by_id.get(secu_id.lower()) or next((r for r in rows if secu_id.lower() in str(r).lower()), {})
            out.append(self._quote_row(row, original_symbol=original))
        return out

    def get_static_info(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        return [SimpleNamespace(symbol=str(symbol or "").strip().upper(), lot_size=1, raw={}) for symbol in symbols]

    def get_account_balance(self, trade_ctx: Any) -> list[Any]:
        return [SimpleNamespace(net_assets=0.0, buy_power=0.0, currency="USD", raw={"note": "usmart_balance_not_mapped"})]

    def get_stock_positions(self, trade_ctx: Any) -> Any:
        client = self._client(trade_ctx)
        rows: list[Any] = []
        for exchange_type in ("0", "5", ""):
            try:
                rows.extend(self._extract_rows(self._data(client.stock_holding(exchange_type))))
            except Exception:
                if exchange_type == "":
                    raise
        positions = [self._position_row(row) for row in rows]
        return SimpleNamespace(channels=[SimpleNamespace(positions=positions)])

    def get_today_orders(self, trade_ctx: Any) -> list[Any]:
        client = self._client(trade_ctx)
        rows: list[Any] = []
        for exchange_type in ("0", "5", ""):
            try:
                rows.extend(self._extract_rows(self._data(client.today_entrust(exchange_type))))
            except Exception:
                if exchange_type == "":
                    raise
        return [self._order_row(row) for row in rows]

    def submit_stock_order(self, trade_ctx: Any, request: StockOrderRequest) -> Any:
        client = self._client(trade_ctx)
        exchange_type, stock_code = self._to_order_symbol(request.symbol)
        raw = client.entrust_order(
            entrust_amount=int(request.submitted_quantity),
            entrust_price=request.submitted_price if request.order_type == "limit" else 0,
            entrust_prop="0" if request.order_type == "limit" else "1",
            entrust_type="0" if request.side == "buy" else "1",
            exchange_type=exchange_type,
            stock_code=stock_code,
            force_entrust_flag=True,
        )
        return self._submit_response(raw)

    def cancel_order(self, trade_ctx: Any, order_id: str) -> None:
        self._client(trade_ctx).modify_order(action_type="0", entrust_id=order_id)

    def get_option_chain_expiry_dates(self, quote_ctx: Any, symbol: str) -> list[Any]:
        raise NotImplementedError("uSMART option chain is not mapped yet")

    def get_option_chain_by_date(self, quote_ctx: Any, symbol: str, expiry_date: Any) -> list[Any]:
        raise NotImplementedError("uSMART option chain is not mapped yet")

    def get_depth(self, quote_ctx: Any, symbol: str) -> Any:
        return self._client(quote_ctx).orderbook(self._to_secu_id(symbol))

    def get_option_quotes(self, quote_ctx: Any, symbols: list[str]) -> list[Any]:
        raise NotImplementedError("uSMART option quotes are not mapped yet")

    def get_order_detail(self, trade_ctx: Any, order_id: str) -> Any:
        rows = self.get_today_orders(trade_ctx)
        return next((row for row in rows if str(getattr(row, "order_id", "")) == str(order_id)), SimpleNamespace(order_id=order_id, raw={}))

    def get_history_candlesticks_by_date(
        self,
        quote_ctx: Any,
        *,
        symbol: str,
        period: Any,
        adjust_type: Any,
        start: Any,
        end: Any,
        trade_sessions: Any,
    ) -> list[Any]:
        raise NotImplementedError("uSMART history candlesticks are not mapped yet")

    def get_calc_indexes(self, quote_ctx: Any, symbols: list[str], indexes: list[Any]) -> list[Any]:
        raise NotImplementedError("uSMART calculated indexes are not mapped yet")

    def get_intraday(self, quote_ctx: Any, symbol: str) -> list[Any]:
        data = self._data(self._client(quote_ctx).timeline(self._to_secu_id(symbol)))
        return self._extract_rows(data)

    def get_watchlist(self, quote_ctx: Any) -> list[Any]:
        raise NotImplementedError("uSMART watchlist is not mapped yet")

    @staticmethod
    def _client(ctx: Any) -> USmartClient:
        return getattr(ctx, "client", ctx)

    @staticmethod
    def _data(raw: Any) -> Any:
        return raw.get("data") if isinstance(raw, dict) and "data" in raw else raw

    @classmethod
    def _extract_rows(cls, data: Any) -> list[Any]:
        if data is None:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, tuple):
            return list(data)
        if isinstance(data, dict):
            for key in ("list", "rows", "items", "data", "records", "result"):
                val = data.get(key)
                if isinstance(val, list):
                    return val
            return [data]
        return [data]

    @staticmethod
    def _get(row: Any, *names: str, default: Any = None) -> Any:
        for name in names:
            if isinstance(row, dict) and name in row:
                return row.get(name)
            if hasattr(row, name):
                return getattr(row, name)
        return default

    @classmethod
    def _quote_row(cls, row: Any, *, original_symbol: str = "") -> Any:
        symbol = cls._from_secu_id(cls._get(row, "secuId", "secuID", "id", default="")) or str(original_symbol or "").upper()
        return SimpleNamespace(
            symbol=symbol,
            last_done=cls._to_float(cls._get(row, "lastPrice", "latestPrice", "price", "last", "now", default=0)),
            timestamp=cls._get(row, "tradeTime", "time", "timestamp", default=None),
            raw=row,
        )

    @classmethod
    def _position_row(cls, row: Any) -> Any:
        symbol = cls._from_parts(
            cls._get(row, "exchangeType", "market", default=""),
            cls._get(row, "stockCode", "secuCode", "symbol", default=""),
        )
        return SimpleNamespace(
            symbol=symbol,
            quantity=cls._to_float(cls._get(row, "currentAmount", "enableAmount", "amount", "qty", "quantity", default=0)),
            cost_price=cls._to_float(cls._get(row, "costPrice", "cost_price", "avgCost", "averageCost", default=0)),
            raw=row,
        )

    @classmethod
    def _order_row(cls, row: Any) -> Any:
        symbol = cls._from_parts(
            cls._get(row, "exchangeType", "market", default=""),
            cls._get(row, "stockCode", "secuCode", "symbol", default=""),
        )
        return SimpleNamespace(
            order_id=str(cls._get(row, "entrustId", "orderId", "id", default="") or ""),
            symbol=symbol,
            side=str(cls._get(row, "entrustType", "side", default="") or ""),
            quantity=cls._to_float(cls._get(row, "entrustAmount", "amount", "qty", "quantity", default=0)),
            price=cls._get(row, "entrustPrice", "price", default=None),
            status=str(cls._get(row, "entrustStatus", "status", default="") or ""),
            raw=row,
        )

    @classmethod
    def _submit_response(cls, raw: Any) -> Any:
        data = cls._data(raw)
        order_id = ""
        if isinstance(data, dict):
            order_id = str(cls._get(data, "entrustId", "orderId", "id", default="") or "")
        return SimpleNamespace(order_id=order_id, raw=raw)

    @classmethod
    def _to_secu_id(cls, symbol: str) -> str:
        sym = str(symbol or "").strip().upper()
        if sym.endswith(".US"):
            return "us" + sym[:-3]
        if sym.endswith(".HK"):
            return "hk" + sym[:-3].zfill(5)
        if sym.endswith(".SH"):
            return "sh" + sym[:-3]
        if sym.endswith(".SZ"):
            return "sz" + sym[:-3]
        return sym

    @classmethod
    def _to_order_symbol(cls, symbol: str) -> tuple[str, str]:
        sym = str(symbol or "").strip().upper()
        if sym.endswith(".HK"):
            return "0", sym[:-3].zfill(5)
        if sym.endswith(".US"):
            return "5", sym[:-3]
        if sym.endswith(".SH"):
            return "1", sym[:-3]
        if sym.endswith(".SZ"):
            return "2", sym[:-3]
        return "", sym

    @classmethod
    def _from_secu_id(cls, secu_id: Any) -> str:
        raw = str(secu_id or "").strip()
        if len(raw) <= 2:
            return ""
        prefix = raw[:2].lower()
        code = raw[2:].upper()
        if prefix == "us":
            return f"{code}.US"
        if prefix == "hk":
            return f"{code.zfill(5)}.HK"
        if prefix == "sh":
            return f"{code}.SH"
        if prefix == "sz":
            return f"{code}.SZ"
        return raw.upper()

    @classmethod
    def _from_parts(cls, exchange_type: Any, stock_code: Any) -> str:
        code = str(stock_code or "").strip().upper()
        ex = str(exchange_type or "").strip().lower()
        if not code:
            return ""
        if ex in {"0", "hk", "hkg"}:
            return f"{code.zfill(5)}.HK"
        if ex in {"5", "us", "usa"}:
            return f"{code}.US"
        if ex in {"1", "sh", "sha"}:
            return f"{code}.SH"
        if ex in {"2", "sz", "sza"}:
            return f"{code}.SZ"
        return code

    @staticmethod
    def _to_float(value: Any) -> float:
        try:
            return float(value or 0)
        except Exception:
            return 0.0
