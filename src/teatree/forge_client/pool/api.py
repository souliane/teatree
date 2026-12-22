from contextlib import AbstractContextManager
from typing import TypedDict, Unpack

import httpx
from httpx._types import (
    AuthTypes,
    CookieTypes,
    HeaderTypes,
    QueryParamTypes,
    RequestContent,
    RequestData,
    RequestExtensions,
    RequestFiles,
    TimeoutTypes,
)

from teatree.forge_client.pool.pool import ForgePool


class RequestOptions(TypedDict, total=False):
    content: RequestContent
    data: RequestData
    files: RequestFiles
    json: object
    params: QueryParamTypes
    headers: HeaderTypes
    cookies: CookieTypes
    auth: AuthTypes
    follow_redirects: bool
    timeout: TimeoutTypes
    extensions: RequestExtensions


def request(method: str, url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return ForgePool.shared().client.request(method, url, **kwargs)


def get(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("GET", url, **kwargs)


def post(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("POST", url, **kwargs)


def put(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("PUT", url, **kwargs)


def delete(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("DELETE", url, **kwargs)


def patch(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("PATCH", url, **kwargs)


def head(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("HEAD", url, **kwargs)


def options(url: str, **kwargs: Unpack[RequestOptions]) -> httpx.Response:
    return request("OPTIONS", url, **kwargs)


def stream(method: str, url: str, **kwargs: Unpack[RequestOptions]) -> AbstractContextManager[httpx.Response]:
    return ForgePool.shared().client.stream(method, url, **kwargs)


def __getattr__(name: str) -> object:
    return getattr(httpx, name)
